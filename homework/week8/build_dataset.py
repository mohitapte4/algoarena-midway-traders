"""Build the HW 8 dataset from the week-8 history.

    python build_dataset.py <path to week08_history>      # about 1-2 minutes

One row per (session, decision tick, symbol): the FEATURES of team/ml_features.py
at the end of tick t, and the label about what follows.

Decision ticks are every H = 60 ticks from t = 120 (when every window is full),
so one row's label window, (t + 1, t + 1 + H], ends before the next decision's
starts: labels never overlap inside a session, and sessions never share rows.

Label (fee-net, three classes), with r = log(mark[t+1+H] / mark[t+1]):
    up   (2)  r >  2 x FEE   a long pays the taker fee on both legs
    down (0)  r < -2 x FEE   a short does
    flat (1)  otherwise      no trade pays for itself
The order reaches the venue at t + 1 (one tick of latency), so r starts there.

Writes build/dataset.parquet.
"""

from __future__ import annotations

import os
import pathlib
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))           # repo root, for team/

from team.ml_features import EQUITIES, FEATURES, SESSION_TICKS, session_features  # noqa: E402

H = 60                 # label horizon in ticks (1 tick = 1 s): the bot holds a minute
FEE = 0.0006           # taker fee per side: 3-sigma's venue, where trader_1 runs (6 bp)
COST = 2 * FEE         # round trip
T0 = 120               # first decision tick
DECISION_TICKS = np.arange(T0, SESSION_TICKS - H - 1, H)
COLUMNS = ["tick", "symbol", "mark", "bid1", "bid_qty1", "ask1", "ask_qty1", "volume"]


def label(r: np.ndarray) -> np.ndarray:
    return np.where(r > COST, 2, np.where(r < -COST, 0, 1))


def session_rows(path: pathlib.Path, session: int) -> pd.DataFrame:
    df = pd.read_parquet(path, columns=COLUMNS)
    df = df[df["symbol"].isin(EQUITIES)]
    feats = session_features(df)
    marks = df.pivot(index="tick", columns="symbol", values="mark")
    rows = feats[feats["tick"].isin(DECISION_TICKS)].copy()
    start = marks.reindex(rows["tick"] + 1).to_numpy()
    end = marks.reindex(rows["tick"] + 1 + H).to_numpy()
    col = rows["symbol"].map({s: i for i, s in enumerate(marks.columns)}).to_numpy()
    idx = np.arange(len(rows))
    rows["r_fwd"] = np.log(end[idx, col] / start[idx, col])
    rows["y"] = label(rows["r_fwd"].to_numpy())
    rows["session"] = session
    return rows[["session", "tick", "symbol", *FEATURES, "r_fwd", "y"]]


def main(root: str) -> int:
    t0 = time.perf_counter()
    files = sorted(pathlib.Path(root, "books").glob("session=*/*.parquet"))
    sessions = [int(f.parent.name.split("=")[1]) for f in files]
    parts = []
    with ProcessPoolExecutor(max_workers=max(1, (os.cpu_count() or 2) - 1)) as pool:
        for i, part in enumerate(pool.map(session_rows, files, sessions, chunksize=8)):
            parts.append(part)
            if (i + 1) % 100 == 0:
                print(f"  {i + 1} sessions, {time.perf_counter() - t0:.0f} s", flush=True)
    data = pd.concat(parts, ignore_index=True)
    before = len(data)
    data = data.dropna(subset=[*FEATURES, "r_fwd"])
    data = data.sort_values(["session", "tick", "symbol"]).reset_index(drop=True)
    out = HERE / "build"
    out.mkdir(exist_ok=True)
    data.to_parquet(out / "dataset.parquet", index=False)
    counts = data["y"].value_counts(normalize=True).sort_index()
    print(f"{len(data):,} rows ({before - len(data)} dropped for missing values), "
          f"{data['session'].nunique()} sessions, {time.perf_counter() - t0:.0f} s")
    print(f"label shares: down {counts.get(0, 0):.1%}, flat {counts.get(1, 0):.1%}, "
          f"up {counts.get(2, 0):.1%}  (H = {H} ticks, round-trip fee {COST:.2%})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "week08_history"))
