"""Walk-forward training, the model ladder, the leakage checks and the artifact.

    python build_dataset.py <week08_history>      # first: build/dataset.parquet
    python train_walkforward.py <week08_history>  # about 15-20 minutes

Everything below was fixed before the first fit and is not tuned on results:
the features and windows (team/ml_features.py), the label (build_dataset.py),
the split, the rungs and their hyperparameters, the seed, and the rule that
keeps a rung. results/trials.csv logs every fit this script makes.

Split: TimeSeriesSplit(n_splits=6, gap=EMBARGO) over rows sorted by session,
tick and symbol. EMBARGO is one session's worth of rows, so the gap always
contains at least one whole session and no session has rows on both sides.

A rung is kept if its mean out-of-sample ROC-AUC beats the last kept rung's
and it is ahead in at least 4 of the 6 folds.

Writes results/ (metric tables, per-fold rows, X.std, timing, trials) and
build/oos_predictions.parquet (for backtest_oos.py), then refits the last
kept rung on every row and saves ../../models/signal_v1.joblib and .json.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
import subprocess
import sys
import time

import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (accuracy_score, f1_score, log_loss, precision_score,
                             recall_score, roc_auc_score)
from sklearn.model_selection import KFold, TimeSeriesSplit
from sklearn.neural_network import MLPClassifier
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.tree import DecisionTreeClassifier

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO))

from build_dataset import COST, FEE, H  # noqa: E402
from team.ml_features import EQUITIES, FEATURES, session_features  # noqa: E402

VERSION = 1
SEED = 7
N_SPLITS = 6
CLASSES = [0, 1, 2]                  # down, flat, up
SIDE = np.array([-1, 0, 1])          # what each predicted class trades

RUNGS = [
    ("logistic", lambda: make_pipeline(
        StandardScaler(), LogisticRegression(C=1.0, max_iter=2000))),
    ("tree", lambda: make_pipeline(
        StandardScaler(), DecisionTreeClassifier(max_depth=6, min_samples_leaf=200,
                                                 random_state=SEED))),
    ("random_forest", lambda: make_pipeline(
        StandardScaler(), RandomForestClassifier(n_estimators=200, max_depth=8,
                                                 min_samples_leaf=100, n_jobs=-1,
                                                 random_state=SEED))),
    ("hist_gb", lambda: make_pipeline(
        StandardScaler(), HistGradientBoostingClassifier(
            max_iter=200, learning_rate=0.05, max_leaf_nodes=31,
            early_stopping=False, random_state=SEED))),
    ("mlp", lambda: make_pipeline(
        StandardScaler(), MLPClassifier(hidden_layer_sizes=(32, 16), alpha=1e-3,
                                        early_stopping=True, max_iter=200,
                                        random_state=SEED))),
]


# ── baselines: fitted on the training fold like a model ─────────────────────

class AlwaysUp:
    """Always buys. Probabilities are the training fold's class shares."""

    name = "always_up"

    def fit(self, X, y):
        self.prior = np.bincount(y, minlength=3) / len(y)
        return self

    def predict_proba(self, X):
        return np.tile(self.prior, (len(X), 1))

    def decide(self, X):
        return np.full(len(X), 1)


class Momentum:
    """Buys after a rise over the last 60 ticks, sells after a fall (the
    momentum rule). Probabilities are the training fold's class shares given
    the sign of ret_60, so it also gets a log-loss and an AUC."""

    name = "momentum"

    def __init__(self, col: int) -> None:
        self.col = col

    def fit(self, X, y):
        up = X[:, self.col] > 0
        self.p_up = np.bincount(y[up], minlength=3) / max(up.sum(), 1)
        self.p_dn = np.bincount(y[~up], minlength=3) / max((~up).sum(), 1)
        return self

    def predict_proba(self, X):
        up = X[:, self.col] > 0
        return np.where(up[:, None], self.p_up, self.p_dn)

    def decide(self, X):
        return np.where(X[:, self.col] > 0, 1, -1)


# ── the metric panel ────────────────────────────────────────────────────────

def max_drawdown(pnl: np.ndarray) -> float:
    curve = np.cumsum(pnl)
    return float(np.max(np.maximum.accumulate(np.r_[0.0, curve])[1:] - curve, initial=0.0))


def panel(y, proba, side, r, sessions) -> dict:
    """Classification, probability and trading metrics on one test fold.

    Trading is at the label level: each traded row earns side x r minus the
    round-trip taker fee, in basis points of one share's price. The spread is
    not in it; backtest_oos.py runs the same decisions through the Week 4
    engine, which crosses the real book.
    """
    pred = np.argmax(proba, axis=1)
    traded = side != 0
    pnl_bp = np.where(traded, side * r - COST, 0.0) * 1e4
    per_session = pd.Series(pnl_bp).groupby(sessions).sum()
    sd = per_session.std(ddof=1)
    return {
        "accuracy": accuracy_score(y, pred),
        "precision": precision_score(y, pred, labels=CLASSES, average="macro", zero_division=0),
        "recall": recall_score(y, pred, labels=CLASSES, average="macro", zero_division=0),
        "f1": f1_score(y, pred, labels=CLASSES, average="macro", zero_division=0),
        "roc_auc": roc_auc_score(y, proba, multi_class="ovr", average="macro", labels=CLASSES),
        "log_loss": log_loss(y, np.clip(proba, 1e-12, 1.0), labels=CLASSES),
        "hit_rate": float(np.mean(side[traded] * r[traded] > 0)) if traded.any() else np.nan,
        "pnl_bp": float(pnl_bp.sum()),
        "pnl_bp_per_trade": float(pnl_bp[traded].mean()) if traded.any() else 0.0,
        "sharpe": float(per_session.mean() / sd) if sd > 0 else 0.0,
        "turnover": float(traded.mean()),
        "max_dd_bp": max_drawdown(pnl_bp),
    }


def split_folds(n_rows: int, embargo: int):
    return list(TimeSeriesSplit(n_splits=N_SPLITS, gap=embargo).split(np.arange(n_rows)))


def run_walkforward(make, X, y, r, sess, folds, *, shuffle_labels=False):
    """Per-fold panels and the out-of-sample probabilities and sides."""
    rows, proba_all, side_all = [], np.full((len(y), 3), np.nan), np.zeros(len(y))
    rng = np.random.default_rng(SEED)
    for k, (tr, te) in enumerate(folds):
        model = make()
        y_tr = rng.permutation(y[tr]) if shuffle_labels else y[tr]
        model.fit(X[tr], y_tr)
        proba = model.predict_proba(X[te])
        side = model.decide(X[te]) if hasattr(model, "decide") else SIDE[np.argmax(proba, 1)]
        rows.append({"fold": k + 1, "train_rows": len(tr), "test_rows": len(te),
                     **panel(y[te], proba, side, r[te], sess[te])})
        proba_all[te], side_all[te] = proba, side
    return pd.DataFrame(rows), proba_all, side_all


def summary(name: str, folds: pd.DataFrame) -> dict:
    out = {"model": name}
    for col in ["accuracy", "precision", "recall", "f1", "roc_auc", "log_loss", "hit_rate",
                "pnl_bp", "pnl_bp_per_trade", "sharpe", "turnover", "max_dd_bp"]:
        out[col] = folds[col].mean()
        out[col + "_sd"] = folds[col].std(ddof=1)
    return out


def log_trial(results: pathlib.Path, name: str, params: str, auc: float, note: str) -> None:
    path = results / "trials.csv"
    new = not path.exists()
    with path.open("a", encoding="utf-8") as f:
        if new:
            f.write("time,model,params_sha,mean_auc,note\n")
        sha = hashlib.sha1(params.encode()).hexdigest()[:10]
        f.write(f"{dt.datetime.now().isoformat(timespec='seconds')},{name},{sha},{auc:.5f},{note}\n")


# ── the dense-label leak demonstration ──────────────────────────────────────

def dense_leak_demo(root: pathlib.Path, n_sessions: int = 20) -> dict:
    """Labels on EVERY tick overlap (each spans 60 ticks), and neighbouring
    rows look alike. A shuffled K-fold puts a row's neighbours in training;
    walk-forward does not. A fully grown tree shows the difference."""
    files = sorted((root / "books").glob("session=*/*.parquet"))[:n_sessions]
    parts = []
    for i, f in enumerate(files):
        df = pd.read_parquet(f, columns=["tick", "symbol", "mark", "bid1", "bid_qty1",
                                         "ask1", "ask_qty1", "volume"])
        df = df[df["symbol"].isin(EQUITIES)]
        feats = session_features(df).sort_values(["symbol", "tick"])
        m = feats.groupby("symbol")["mark"]
        feats["r"] = np.log(m.shift(-(H + 1)) / m.shift(-1))
        feats["session"] = i
        parts.append(feats.dropna(subset=[*FEATURES, "r"]))
    d = pd.concat(parts).sort_values(["session", "tick", "symbol"])
    X = d[FEATURES].to_numpy()
    y = np.where(d["r"] > COST, 2, np.where(d["r"] < -COST, 0, 1))
    embargo = int(d.groupby("session").size().max())
    out = {"rows": len(d), "sessions": n_sessions}
    for label, splitter in (("shuffled_kfold", KFold(N_SPLITS, shuffle=True, random_state=SEED)),
                            ("walk_forward", TimeSeriesSplit(N_SPLITS, gap=embargo))):
        accs = []
        for tr, te in splitter.split(X):
            tree = DecisionTreeClassifier(random_state=SEED).fit(X[tr], y[tr])
            accs.append(accuracy_score(y[te], tree.predict(X[te])))
        out[label] = float(np.mean(accs))
    out["majority_share"] = float(np.bincount(y).max() / len(y))
    return out


def git_sha() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO,
                                       text=True).strip()
    except Exception:
        return "unknown"


def main(root: str) -> int:
    t_start = time.perf_counter()
    results = HERE / "results"
    results.mkdir(exist_ok=True)
    data = pd.read_parquet(HERE / "build" / "dataset.parquet")
    data = data.sort_values(["session", "tick", "symbol"]).reset_index(drop=True)
    X = data[FEATURES].to_numpy(dtype=float)
    y = data["y"].to_numpy(dtype=int)
    r = data["r_fwd"].to_numpy(dtype=float)
    sess = data["session"].to_numpy()

    std = pd.Series(X.std(0), index=FEATURES)
    print("X.std(0) before training:")
    print(std.to_string(float_format=lambda v: f"{v:.6g}"))
    std.rename("std").to_csv(results / "x_std.csv")

    embargo = int(data.groupby("session").size().max())
    folds = split_folds(len(y), embargo)
    for tr, te in folds:
        assert not set(sess[tr]) & set(sess[te]), "a session on both sides of a split"
        assert tr.max() + embargo < te.min()
    print(f"\n{len(y):,} rows, {data['session'].nunique()} sessions, embargo {embargo} rows "
          f"(one session), {N_SPLITS} walk-forward folds")

    per_fold, table, oos = [], [], data[["session", "tick", "symbol", "r_fwd", "y"]].copy()
    ret60 = FEATURES.index("ret_60")
    for base in (AlwaysUp(), Momentum(ret60)):
        f, proba, side = run_walkforward(lambda b=base: b, X, y, r, sess, folds)
        f.insert(0, "model", base.name)
        per_fold.append(f)
        table.append(summary(base.name, f))
        oos[f"side_{base.name}"] = side
        log_trial(results, base.name, "baseline", table[-1]["roc_auc"], "baseline")
        print(f"  {base.name:<14} AUC {table[-1]['roc_auc']:.4f}  hit {table[-1]['hit_rate']:.3f}"
              f"  P&L {table[-1]['pnl_bp']:+,.0f} bp")

    kept, ladder = None, []
    for name, make in RUNGS:
        t0 = time.perf_counter()
        f, proba, side = run_walkforward(make, X, y, r, sess, folds)
        f.insert(0, "model", name)
        per_fold.append(f)
        row = summary(name, f)
        table.append(row)
        oos[f"side_{name}"] = side
        oos[[f"p_{name}_{c}" for c in ("down", "flat", "up")]] = proba
        log_trial(results, name, repr(make().get_params()), row["roc_auc"], "ladder")
        if kept is None:
            verdict, kept = "kept (first rung)", (name, f, make)
        else:
            ahead = int((f["roc_auc"].to_numpy() > kept[1]["roc_auc"].to_numpy()).sum())
            better = row["roc_auc"] > kept[1]["roc_auc"].mean() and ahead >= 4
            verdict = (f"kept: beats {kept[0]} in {ahead}/6 folds" if better
                       else f"dropped: ahead of {kept[0]} in {ahead}/6 folds")
            if better:
                kept = (name, f, make)
        ladder.append({"rung": name, "mean_auc": row["roc_auc"], "verdict": verdict})
        print(f"  {name:<14} AUC {row['roc_auc']:.4f} ± {row['roc_auc_sd']:.4f}  "
              f"log-loss {row['log_loss']:.4f}  hit {row['hit_rate']:.3f}  "
              f"P&L {row['pnl_bp']:+,.0f} bp  {time.perf_counter() - t0:.0f} s  -> {verdict}")

    best_name, best_folds, best_make = kept
    pd.concat(per_fold).to_csv(results / "per_fold_metrics.csv", index=False)
    pd.DataFrame(table).to_csv(results / "metrics_summary.csv", index=False)
    pd.DataFrame(ladder).to_csv(results / "ladder.csv", index=False)
    oos["best"] = best_name
    oos.to_parquet(HERE / "build" / "oos_predictions.parquet", index=False)

    # ── leakage gap: shuffled K-fold minus walk-forward, same model ─────────
    gaps = []
    for name, make in [RUNGS[0], (best_name, best_make)]:
        if gaps and name == gaps[0]["model"]:
            continue
        aucs = []
        for tr, te in KFold(N_SPLITS, shuffle=True, random_state=SEED).split(X):
            m = make().fit(X[tr], y[tr])
            aucs.append(roc_auc_score(y[te], m.predict_proba(X[te]), multi_class="ovr",
                                      labels=CLASSES))
        wf = next(t["roc_auc"] for t in table if t["model"] == name)
        gaps.append({"model": name, "shuffled_kfold_auc": float(np.mean(aucs)),
                     "walk_forward_auc": wf, "gap": float(np.mean(aucs)) - wf})
        log_trial(results, name, "shuffled-kfold", float(np.mean(aucs)), "leakage gap")
        print(f"  leakage gap {name}: shuffled {np.mean(aucs):.4f} - walk-forward {wf:.4f} "
              f"= {np.mean(aucs) - wf:+.4f}")
    dense = dense_leak_demo(pathlib.Path(root))
    print(f"  dense overlapping labels, fully grown tree: shuffled K-fold accuracy "
          f"{dense['shuffled_kfold']:.3f}, walk-forward {dense['walk_forward']:.3f}, "
          f"majority class {dense['majority_share']:.3f}")

    # ── shuffled-label control on the kept model ────────────────────────────
    ctrl, _, _ = run_walkforward(best_make, X, y, r, sess, folds, shuffle_labels=True)
    control = summary(f"{best_name} (shuffled labels)", ctrl)
    log_trial(results, best_name, "shuffled-labels", control["roc_auc"], "control")
    print(f"  shuffled-label control ({best_name}): AUC {control['roc_auc']:.4f}, "
          f"accuracy {control['accuracy']:.3f}")
    json.dump({"leakage_gap": gaps, "dense_demo": dense, "shuffled_label_control": control},
              open(results / "leakage.json", "w"), indent=1)

    # ── freeze: refit the kept rung on every row, save, time one prediction ─
    final = best_make().fit(X, y)
    models = REPO / "models"
    models.mkdir(exist_ok=True)
    path = models / f"signal_v{VERSION}.joblib"
    joblib.dump(final, path)
    best_row = next(t for t in table if t["model"] == best_name)
    from threadpoolctl import threadpool_limits
    lat = []
    with threadpool_limits(limits=1):          # as team/ml_trader.py runs it
        for i in range(2000):
            x = X[i % len(X)][None, :]
            t0 = time.perf_counter()
            final.predict_proba(x)
            lat.append(time.perf_counter() - t0)
    lat = np.array(lat[100:]) * 1e6
    timing = {"predict_us_p50": float(np.percentile(lat, 50)),
              "predict_us_p99": float(np.percentile(lat, 99)), "threads": 1}
    meta = {
        "version": VERSION,
        "model": best_name,
        "features": FEATURES,
        "classes": {"0": "down", "1": "flat", "2": "up"},
        "label": {"horizon_ticks": H, "fee_per_side": FEE, "round_trip": COST,
                  "rule": "up if r > 2*fee, down if r < -2*fee, else flat; "
                          "r = log(mark[t+1+H] / mark[t+1])"},
        "trained_through": f"week08_history session {int(sess.max()):04d} "
                           f"({data['session'].nunique()} sessions, {len(y)} rows)",
        "created_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "git_sha": git_sha(),
        "sklearn": sklearn.__version__,
        "seed": SEED,
        "params": {k: repr(v) for k, v in final.get_params().items() if "__" in k},
        "metrics": {k: (round(v, 6) if isinstance(v, float) else v) for k, v in best_row.items()},
        "oos_hit_rate": best_row["hit_rate"],
        "oos_hit_rate_sd": best_row["hit_rate_sd"],
        "timing": timing,
        "artifact_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    json.dump(meta, open(models / f"signal_v{VERSION}.json", "w"), indent=1)
    json.dump(timing, open(results / "timing.json", "w"), indent=1)
    print(f"\nsaved {path.name} ({best_name}, {path.stat().st_size / 1e6:.1f} MB): one prediction "
          f"p50 {timing['predict_us_p50']:.0f} us, p99 {timing['predict_us_p99']:.0f} us; "
          f"total {time.perf_counter() - t_start:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "week08_history"))
