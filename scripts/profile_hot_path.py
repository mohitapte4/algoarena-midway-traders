#!/usr/bin/env python
"""
scripts/profile_hot_path.py — time a trader seat's decision path on a tape.

    python scripts/profile_hot_path.py sessions/<tape>.jsonl.gz --seat momentum
    python scripts/profile_hot_path.py sessions/<tape>.jsonl.gz --compare 24bc10f

Method. The recorded session is fed to a real seat the way the live bot sees
it: every book snapshot goes into the engine's own MarketData (and, for code
that has them, the seat's on_mark and on_book hooks, as team.venue.TeamBot
does: on_mark feeds the lead-lag link tracker), session
events go to on_event, and on_tick runs every 0.1 s of tape time, as the live
trading loop does with TICK_INTERVAL=0.1. The seat's clock is the tape's, so
its windows, samplers and timers behave as they did that day. Each on_tick
call is timed with time.perf_counter_ns(); on_book calls are timed
separately. Orders are not matched, so positions stay where they started
(20 shares of each name and $300,000) for every variant alike.

--compare COMMIT runs three variants, each in a fresh process, REPEATS times,
and prints one table (median of the repeats):
    before   the seats as of COMMIT (a git worktree of it)
    rescan   today's seats, but never fed on_book, so every tick rebuilds the
             averages from MarketData.prices() (the pre-Week-7 way)
    after    today's seats as they run live: rolling windows fed on_book
--cprofile FILE writes a cProfile of one run of the current code.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import pathlib
import statistics
import subprocess
import sys
import tempfile
import time

TICK_SEC = 0.1
REPEATS = 3
SEATS = {"momentum": ("team.momentum_trader", "MomentumTrader"),
         "meanrev": ("team.mean_reversion_trader", "MeanReversionTrader")}


def records(path: str):
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not rec.get("aux"):
                yield float(rec["ts"]), rec["msg"]


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class Portfolio:
    """The read surface on_tick uses, with the seat's start-of-session grant."""

    def __init__(self, symbols) -> None:
        self.cash = 300_000.0
        self.positions = {s: 20 for s in symbols}
        self.realized_pnl = self.total_fees_paid = 0.0

    def net_worth(self, market) -> float:
        return self.cash + sum(q * (market.mid_price(s) or 0.0)
                               for s, q in self.positions.items())

    def can_buy(self, symbol, qty, price) -> bool:
        return self.cash >= qty * price * 1.001

    def can_sell(self, symbol, qty) -> bool:
        return self.positions.get(symbol, 0) >= qty


def pct(values: list[int], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, max(0, int(round(q / 100 * len(s))) - 1))] / 1000.0


def run_once(tape: str, seat: str, feed_on_book: bool, profile: str | None) -> dict:
    """One pass of the tape through one seat (imports come from sys.path)."""
    import logging
    logging.disable(logging.CRITICAL)
    import arena  # noqa: F401  (puts engine/ on sys.path)
    from shared.messages import BookSnapshot
    from trader.trader import MarketData
    module, cls = SEATS[seat]
    Seat = getattr(__import__(module, fromlist=[cls]), cls)

    data = list(records(tape))
    symbols = sorted({m["symbol"] for _, m in data if m.get("type") == "book_snapshot"
                      and m.get("asset_type", "equity") == "equity"})
    clock = Clock()
    bot = Seat(clock=clock)
    market, portfolio = MarketData(), Portfolio(symbols)
    on_book = getattr(bot, "on_book", None) if feed_on_book else None
    on_mark = getattr(bot, "on_mark", None)
    tick_ns, book_ns = [], []
    next_tick = None
    profiler = None
    if profile:
        import cProfile
        profiler = cProfile.Profile()
        profiler.enable()
    for ts, msg in data:
        if next_tick is None:
            next_tick = ts
        while next_tick <= ts:
            clock.t = next_tick
            t0 = time.perf_counter_ns()
            bot.on_tick(market, portfolio)
            tick_ns.append(time.perf_counter_ns() - t0)
            next_tick += TICK_SEC
        clock.t = ts
        kind = msg.get("type")
        if kind == "book_snapshot":
            snap = BookSnapshot(**msg)
            market.update_book(snap)
            if snap.ref_price > 0 and hasattr(bot, "marks"):
                bot.marks[snap.symbol] = snap.ref_price
                if on_mark is not None:
                    on_mark(snap.symbol, snap.ref_price)
            if on_book is not None:
                t0 = time.perf_counter_ns()
                on_book(snap.symbol, snap.mid_price)
                book_ns.append(time.perf_counter_ns() - t0)
        elif kind == "session_event" and msg.get("event") not in ("SESSION_OPEN",
                                                                  "SESSION_CLOSED"):
            bot.on_event(msg.get("event", ""), msg.get("message", ""), msg.get("data") or {})
    if profiler is not None:
        profiler.disable()
        profiler.dump_stats(profile)
    return {"ticks": len(tick_ns), "mean_us": statistics.fmean(tick_ns) / 1000.0,
            "p50_us": pct(tick_ns, 50), "p90_us": pct(tick_ns, 90),
            "p99_us": pct(tick_ns, 99), "max_us": max(tick_ns) / 1000.0,
            "total_s": sum(tick_ns) / 1e9,
            "on_book_calls": len(book_ns),
            "on_book_mean_us": statistics.fmean(book_ns) / 1000.0 if book_ns else 0.0,
            "snapshots": sum(1 for _, m in data if m.get("type") == "book_snapshot")}


def child(repo: pathlib.Path, tape: str, seat: str, feed: bool) -> dict:
    """run_once in a fresh interpreter with `repo` first on the path."""
    code = ("import json, sys; sys.path[:0] = [sys.argv[1], sys.argv[1] + '/engine']; "
            "sys.path.insert(0, sys.argv[2]); import profile_hot_path as p; "
            "print(json.dumps(p.run_once(sys.argv[3], sys.argv[4], sys.argv[5] == '1', None)))")
    out = subprocess.run([sys.executable, "-c", code, str(repo),
                          str(pathlib.Path(__file__).resolve().parent), tape, seat,
                          "1" if feed else "0"],
                         capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONUTF8": "1"})
    return json.loads(out.stdout.strip().splitlines()[-1])


def compare(tape: str, commit: str, seats: list[str]) -> list[dict]:
    here = pathlib.Path(__file__).resolve().parent.parent
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="hotpath_"))
    old = tmp / "before"
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(old), commit],
                   cwd=here, check=True)
    rows = []
    try:
        for seat in seats:
            for name, repo, feed in (("before", old, True), ("rescan", here, False),
                                     ("after", here, True)):
                runs = [child(repo, tape, seat, feed) for _ in range(REPEATS)]
                best = sorted(runs, key=lambda r: r["mean_us"])[len(runs) // 2]
                rows.append({"seat": seat, "variant": name,
                             "code": commit if name == "before" else "HEAD",
                             "repeats": REPEATS,
                             "mean_us_all_runs": [round(r["mean_us"], 1) for r in runs],
                             **best})
                print(f"  {seat:<9} {name:<7} {best['ticks']:>6} ticks  "
                      f"mean {best['mean_us']:7.1f} us  p50 {best['p50_us']:7.1f}  "
                      f"p99 {best['p99_us']:8.1f}  max {best['max_us']:9.1f}  "
                      f"on_book {best['on_book_mean_us']:5.2f} us", flush=True)
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(old)], cwd=here)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("tape")
    ap.add_argument("--seat", choices=sorted(SEATS), action="append")
    ap.add_argument("--compare", metavar="COMMIT")
    ap.add_argument("--cprofile", metavar="FILE")
    ap.add_argument("--out", metavar="JSON", help="write the comparison rows here")
    args = ap.parse_args()
    seats = args.seat or sorted(SEATS)
    if args.compare:
        rows = compare(args.tape, args.compare, seats)
        if args.out:
            pathlib.Path(args.out).write_text(json.dumps(rows, indent=1))
        return 0
    here = pathlib.Path(__file__).resolve().parent.parent
    sys.path[:0] = [str(here), str(here / "engine")]
    for seat in seats:
        print(seat, json.dumps(run_once(args.tape, seat, True, args.cprofile)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
