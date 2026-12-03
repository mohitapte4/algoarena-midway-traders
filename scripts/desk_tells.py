#!/usr/bin/env python
"""
scripts/desk_tells.py — the house desk's tells in the week 9 history.

    python scripts/desk_tells.py ../data/week09_history

Label. For each tell, what the desk did next: a block is 3 or more
consecutive ticks of desk prints in one name, one side, at one constant
size of 9 or more (the desk working a large order). A tell's label is the
side of the block that starts exactly 3 ticks after it, relative to the
tell (+1 the same side, -1 the other), or 0 if none does. Labelling the
mark instead would mix in the desk working back to flat after each block,
which is the trap the week 9 starter warns about.

Tells: desk prints of 8 shares or fewer with no other desk print in the
name in the same tick or the 3 ticks before.

The rule is learnt on sessions 0-139 (the majority label of each cell of
size x "previous tell in the name on the same side") and tested on sessions
140-199. The script also replays every desk print through team.desk.DeskWatch,
the code the seats run, one tick per second, and checks it finds the same
tells and makes the same calls. Writes results/finale/desk_tells.json.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

import duckdb
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from team import desk  # noqa: E402

TRAIN_SESSIONS = 140


def load(root: str) -> pd.DataFrame:
    con = duckdb.connect()
    return con.execute(f"""
        SELECT session, tick, symbol, price, quantity AS qty, buyer_id, seller_id,
               CASE WHEN buyer_id = 'house_desk' THEN 1 ELSE -1 END AS side
        FROM read_parquet('{root}/trades/*.parquet')
        WHERE buyer_id = 'house_desk' OR seller_id = 'house_desk'
        ORDER BY session, tick, symbol""").fetchdf()


def label_tells(d: pd.DataFrame) -> pd.DataFrame:
    key = ["session", "symbol", "tick"]
    g = (d.assign(sq=d.side * d.qty).groupby(key)
         .agg(sq=("sq", "sum"), n=("sq", "size"), price=("price", "first")).reset_index())
    g["q"], g["s"] = g.sq.abs(), np.sign(g.sq)
    g = g.sort_values(key).reset_index(drop=True)
    same = ((g.session == g.session.shift()) & (g.symbol == g.symbol.shift())
            & (g.tick == g.tick.shift() + 1) & (g.s == g.s.shift()) & (g.q == g.q.shift()))
    g["run"] = (~same).cumsum()
    runs = g.groupby("run").agg(session=("session", "first"), symbol=("symbol", "first"),
                                tick=("tick", "first"), length=("tick", "size"),
                                q=("q", "first"), bs=("s", "first"))
    blocks = runs[(runs.q >= 9) & (runs.length >= 3)][["session", "symbol", "tick", "bs"]]
    # the desk's activity in the 3 ticks before
    prev = g.groupby(["session", "symbol"]).tick.shift()
    g["quiet"] = (g.tick - prev).fillna(1e9) > 3
    tells = g[(g.q <= desk.TELL_MAX_QTY) & (g.n == 1) & g.quiet].copy()
    tells["start"] = tells.tick + 3
    tells = tells.merge(blocks.rename(columns={"tick": "start"}),
                        on=["session", "symbol", "start"], how="left")
    tells["y"] = (tells.bs.fillna(0) * tells.s).astype(int)
    tells = tells.sort_values(key).reset_index(drop=True)
    prev_side = tells.groupby(["session", "symbol"]).s.shift()
    tells["repeat"] = prev_side == tells.s
    return tells.drop(columns=["start", "bs", "run", "quiet"], errors="ignore")


def score(t: pd.DataFrame, table: dict) -> dict:
    call = np.array([table.get((q, r), 0) for q, r in zip(t.q, t.repeat)])
    has_block, called = t.y != 0, call != 0
    both = has_block & called
    trade = both & t.q.isin(desk.TRADE_SIZES)
    none_called = call == 0
    return {"tells": int(len(t)),
            "direction_right": float((call[both] == t.y[both]).mean()),
            "direction_right_sizes_3_6": float((call[trade] == t.y[trade]).mean()),
            "scored_sizes_3_6": int(trade.sum()),
            "no_block_when_called_none": float((t.y[none_called] == 0).mean()),
            "follow_the_tell": float((t.y[has_block] == 1).mean()),
            "fade_the_tell": float((t.y[has_block] == -1).mean())}


def replay(d: pd.DataFrame, tells: pd.DataFrame) -> dict:
    """The desk prints through DeskWatch, tick t at t seconds."""
    found = {}
    for session, part in d.groupby("session", sort=True):
        watch = desk.DeskWatch()
        base = session * 1e6
        for i, r in enumerate(part.itertuples(index=False)):
            now = base + r.tick + (i % 50) * 0.001
            watch.on_print(r.symbol, r.qty, r.buyer_id, r.seller_id, r.price, now)
            for tell in watch.due(now):
                found[(session, tell.symbol, int(round(tell.t0 - base)))] = tell.direction
        for tell in watch.due(base + 1e5):
            found[(session, tell.symbol, int(round(tell.t0 - base)))] = tell.direction
    want = {(r.session, r.symbol, r.tick): int(r.s * desk.RULE[(int(r.q), bool(r.repeat))])
            for r in tells.itertuples(index=False)}
    common = set(found) & set(want)
    return {"tells_in_analysis": len(want), "tells_found_live": len(found),
            "found_by_both": len(common),
            "same_call": float(np.mean([found[k] == want[k] for k in common]))}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("history")
    ap.add_argument("--out", default=str(ROOT / "results" / "finale" / "desk_tells.json"))
    args = ap.parse_args()
    d = load(args.history)
    tells = label_tells(d)
    train, test = tells[tells.session < TRAIN_SESSIONS], tells[tells.session >= TRAIN_SESSIONS]
    learnt = {}
    for (q, r), cell in train.groupby(["q", "repeat"]):
        learnt[(int(q), bool(r))] = int(cell.y.value_counts().idxmax())
    rule = {k: v for k, v in desk.RULE.items()}
    report = {"desk_prints": int(len(d)), "tells": int(len(tells)),
              "label_counts": {str(k): int(v) for k, v in tells.y.value_counts().items()},
              "learnt_on_train_matches_team_desk_RULE": learnt == rule,
              "train": score(train, learnt), "test": score(test, learnt)}
    cells = []
    for (q, r), cell in tells.groupby(["q", "repeat"]):
        vc = cell.y.value_counts()
        cells.append({"size": int(q), "previous_same_side": bool(r),
                      "same": int(vc.get(1, 0)), "opposite": int(vc.get(-1, 0)),
                      "none": int(vc.get(0, 0)), "rule": rule[(int(q), bool(r))]})
    report["cells"] = cells
    call = np.array([rule[(int(q), bool(r))] for q, r in zip(test.q, test.repeat)])
    m = (test.y != 0).to_numpy() & (call != 0)
    per = (pd.DataFrame({"s": test.session[m], "ok": call[m] == test.y[m]})
           .groupby("s").ok.mean())
    report["test_per_session"] = {"min": float(per.min()), "median": float(per.median()),
                                  "max": float(per.max()), "sessions": int(len(per))}
    report["replay_through_DeskWatch"] = replay(d, tells)
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "cells"}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
