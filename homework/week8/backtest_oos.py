"""Run the out-of-sample decisions through our Week 4 backtester, with fees.

    python backtest_oos.py <week08_history>      # after train_walkforward.py; a few minutes

The decisions are the ones train_walkforward.py made on each test fold
(build/oos_predictions.parquet): every row there was predicted by a model that
never saw its session. Each out-of-sample session is replayed through
homework/week4/backtest_parquet.run, the engine of HW 4: a decision at the end
of tick t reaches the venue at t + 1, fills against the book at the touch (two
levels in the history, the first one used), and every fill pays the taker fee.
Unlike the label-level P&L in train_walkforward.py, this pays the spread.

Each decision sets a target position of +QTY, 0 or -QTY shares on top of the
20 granted shares, held until the next decision H ticks later; after the last
decision of a session the position goes back to the grant. P&L is reported
against doing nothing, so the granted shares' drift cancels out.

Writes results/backtest_sessions.csv, results/backtest_summary.csv and
results/equity_oos.png.
"""

from __future__ import annotations

import os
import pathlib
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[0] / "week4"))     # the HW 4 engine
sys.path.insert(0, str(HERE))

from backtest_parquet import EQUITIES, Book, DoNothing, Signal, Strategy, Tape, run  # noqa: E402
from build_dataset import FEE, H  # noqa: E402

QTY = 10              # shares per position
SEED = 20             # shares the engine grants per symbol at the start
SLIP = 0.001          # a buy may pay up to 10 bp over the ask seen at t (and a sell under the bid)
STRATEGIES = ["always_up", "momentum", "logistic"]


class Decisions(Strategy):
    """Target positions from a table of (tick, symbol) -> side."""

    def __init__(self, name: str, sides: dict[tuple[int, str], int], last: dict[str, int]):
        self.name, self.sides, self.last = name, sides, last

    def on_tick(self, now, market, pf):
        orders = []
        for s in EQUITIES:
            side = self.sides.get((now, s))
            if side is None:
                if self.last.get(s) is None or now != self.last[s] + H:
                    continue
                side = 0                                  # the last hold is over
            want = SEED + side * QTY - pf.working(s)
            if want > 0 and market.best_ask(s):
                orders.append(Signal(symbol=s, side="buy", quantity=want,
                                     price=round(market.best_ask(s) * (1 + SLIP), 2)))
            elif want < 0 and market.best_bid(s):
                orders.append(Signal(symbol=s, side="sell", quantity=-want,
                                     price=round(market.best_bid(s) * (1 - SLIP), 2)))
        return orders


def load_session(path: pathlib.Path) -> Tape:
    df = pd.read_parquet(path, columns=["tick", "symbol", "mark", "bid1", "bid_qty1", "bid2",
                                        "bid_qty2", "ask1", "ask_qty1", "ask2", "ask_qty2"])
    df = df[df["symbol"].isin(EQUITIES)]
    books_at: dict[int, list] = defaultdict(list)
    for r in df.itertuples(index=False):
        bids = [(p, q) for p, q in ((r.bid1, r.bid_qty1), (r.bid2, r.bid_qty2))
                if p == p and q == q and q > 0]
        asks = [(p, q) for p, q in ((r.ask1, r.ask_qty1), (r.ask2, r.ask_qty2))
                if p == p and q == q and q > 0]
        mid = (bids[0][0] + asks[0][0]) / 2 if bids and asks else r.mark
        books_at[int(r.tick)].append((r.symbol, Book(int(r.tick), mid, bids, asks)))
    ticks = list(range(min(books_at), max(books_at) + 1))
    return Tape(ticks, books_at, {}, {})


def one_session(args) -> list[dict]:
    path, session, frame, names = args
    tape = load_session(path)
    kw = dict(fee=FEE, latency=1, mode="touch", long_only=False, cap=400,
              seed_shares=SEED, split=tape.ticks[-1])
    base = run(DoNothing(), tape, **kw)
    out = []
    for name in names:
        col = frame[f"side_{name}"].to_numpy()
        sides = {(int(t), s): int(v) for t, s, v in zip(frame["tick"], frame["symbol"], col)}
        last = frame.groupby("symbol")["tick"].max().to_dict()
        res = run(Decisions(name, sides, last), tape, **kw)
        out.append({"session": session, "strategy": name, "pnl_vs_nothing": res.pnl - base.pnl,
                    "fees": res.fees, "fills": res.fills, "max_dd": res.max_dd})
    return out


def summarise(df: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for name, g in df.groupby("strategy", sort=False):
        pnl = g.sort_values("session")["pnl_vs_nothing"].to_numpy()
        curve = np.cumsum(pnl)
        dd = np.max(np.maximum.accumulate(np.r_[0.0, curve])[1:] - curve, initial=0.0)
        sd = pnl.std(ddof=1)
        rows.append({"strategy": name, "sessions": len(pnl), "total_pnl": pnl.sum(),
                     "mean_per_session": pnl.mean(), "sd_per_session": sd,
                     "sharpe_per_session": pnl.mean() / sd if sd > 0 else 0.0,
                     "t_stat": pnl.mean() / sd * np.sqrt(len(pnl)) if sd > 0 else 0.0,
                     "max_drawdown": dd, "fills_per_session": g["fills"].mean(),
                     "fees_per_session": g["fees"].mean()})
    return pd.DataFrame(rows)


def main(root: str) -> int:
    t0 = time.perf_counter()
    oos = pd.read_parquet(HERE / "build" / "oos_predictions.parquet")
    best = oos["best"].iloc[0]
    names = STRATEGIES + ([best] if best not in STRATEGIES else [])
    tested = oos[oos[f"p_{names[2]}_up"].notna()]          # rows predicted out of sample
    jobs = []
    for session, frame in tested.groupby("session"):
        path = next(pathlib.Path(root, "books", f"session={session:04d}").glob("*.parquet"))
        jobs.append((path, session, frame[["tick", "symbol", *[f"side_{n}" for n in names]]],
                     names))
    rows = []
    with ProcessPoolExecutor(max_workers=max(1, (os.cpu_count() or 2) - 1)) as pool:
        for i, part in enumerate(pool.map(one_session, jobs, chunksize=4)):
            rows.extend(part)
            if (i + 1) % 100 == 0:
                print(f"  {i + 1}/{len(jobs)} sessions, {time.perf_counter() - t0:.0f} s",
                      flush=True)
    df = pd.DataFrame(rows)
    results = HERE / "results"
    df.to_csv(results / "backtest_sessions.csv", index=False)
    summary = summarise(df)
    summary.to_csv(results / "backtest_summary.csv", index=False)
    print(summary.to_string(index=False, float_format=lambda v: f"{v:,.2f}"))

    plot(df, results)
    print(f"wrote results/equity_oos.png ({time.perf_counter() - t0:.0f} s)")
    return 0


def plot(df: pd.DataFrame, results: pathlib.Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter
    fig, ax = plt.subplots(figsize=(9, 4.8))
    colours = {"always_up": "#eb6834", "momentum": "#1baf7a", "logistic": "#2a78d6"}
    for name, g in df.groupby("strategy", sort=False):
        curve = g.sort_values("session")["pnl_vs_nothing"].cumsum().to_numpy()
        ax.plot(np.arange(1, len(curve) + 1), curve, lw=1.8,
                color=colours.get(name, "#6250d6"), label=name.replace("_", " "))
    ax.axhline(0, color="#888", lw=0.8)
    ax.set_xlabel("out-of-sample sessions, in time order")
    ax.set_ylabel("cumulative P&L vs doing nothing")
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"${v / 1000:,.0f}k"))
    ax.set_title(f"Out-of-sample decisions through the Week 4 backtester "
                 f"(taker fee {FEE:.2%}, spread paid, {QTY} shares)", loc="left", fontsize=10)
    ax.grid(alpha=0.3)
    ax.legend(frameon=False)
    fig.tight_layout()
    fig.savefig(results / "equity_oos.png", dpi=150)
    plt.close(fig)


if __name__ == "__main__":
    if "--plot-only" in sys.argv:          # redraw from results/backtest_sessions.csv
        plot(pd.read_csv(HERE / "results" / "backtest_sessions.csv"), HERE / "results")
        sys.exit(0)
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "week08_history"))
