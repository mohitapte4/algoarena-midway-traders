#!/usr/bin/env python
"""
scripts/finale_rehearsal.py — the two trader seats through a finale-style tape.

    python scripts/finale_rehearsal.py --history ../data/week09_history \\
        --headlines ../finale_headlines_practice.csv --session 150 --ticks 900

There is no recording of a finale venue, so this builds one: a week 9
session from the history (a test session, not one the tell rule was learnt
on), one tick a second, with its books, every print (the house desk's
included), and a practice headline as a NEWS event every 40 ticks. The tape
is served by scripts/replay_seats.py's SeatReplay; trader_1 (momentum) and
trader_2 (mean reversion) run as they do live, as separate processes, and
write their logs and journals, which are moved to results/finale/rehearsal/.

Then it scores the journals the way the finale page describes:
  tells     every tell on the tape (scripts/desk_tells.py's labels), and the
            two seats' net order side in the name over the next 8 ticks:
            how many tells got a view, and how many of those views were on
            the side the desk's block then went
  headlines the net order side between each headline and 60 s later, against
            the practice file's tone; and the share of neutral headlines
            traded at all
Orders are not matched (the tape is fixed), so this tests the calls and the
order flow, not fills or P&L.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
from datetime import datetime

import duckdb
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
import desk_tells  # noqa: E402
from replay_seats import SeatReplay  # noqa: E402
from team.journal import read  # noqa: E402

PORT = 8811
OUT = ROOT / "results" / "finale" / "rehearsal"
SEATS = {"midway_traders_trader_1": "team.momentum_trader",
         "midway_traders_trader_2": "team.mean_reversion_trader"}
NEWS_EVERY = 40
TELL_WINDOW = 8          # ticks
NEWS_WINDOW = 60         # seconds


def build_tape(history: str, headlines: str, session: int, ticks: int, base: float):
    con = duckdb.connect()
    books = con.execute(f"""
        SELECT * FROM read_parquet('{history}/books/*/*.parquet', hive_partitioning=1)
        WHERE CAST(session AS BIGINT) = {session} AND tick < {ticks} ORDER BY tick, symbol
    """).fetchdf()
    trades = con.execute(f"""
        SELECT * FROM read_parquet('{history}/trades/*.parquet')
        WHERE session = {session} AND tick < {ticks} ORDER BY tick
    """).fetchdf()
    news = pd.read_csv(headlines)
    symbols = sorted(books.symbol.unique())
    news = news[news.symbol.isin(symbols)].sample(frac=1.0, random_state=session)
    msgs: list[tuple[float, dict]] = [
        (base - 2.0, {"type": "session_event", "event": "SESSION_OPEN", "message": "open",
                      "data": {"scenario": {"flags": {"shorts_allowed": True}}}}),
        (base - 1.0, {"type": "session_event", "event": "FEE_SCHEDULE",
                      "message": "fees", "data": {"taker": 0.001, "rebate": 0.0005}})]
    for r in books.itertuples(index=False):
        bids = [[float(p), float(q)] for p, q in ((r.bid1, r.bid_qty1), (r.bid2, r.bid_qty2))
                if p == p and q == q and p]
        asks = [[float(p), float(q)] for p, q in ((r.ask1, r.ask_qty1), (r.ask2, r.ask_qty2))
                if p == p and q == q and p]
        mid = (bids[0][0] + asks[0][0]) / 2 if bids and asks else float(r.mark)
        msgs.append((base + r.tick, {
            "type": "book_snapshot", "symbol": r.symbol, "bids": bids, "asks": asks,
            "mid_price": mid, "spread": (asks[0][0] - bids[0][0]) if bids and asks else 0.0,
            "ref_price": float(r.mark), "asset_type": "equity"}))
    for i, r in enumerate(trades.itertuples(index=False)):
        msgs.append((base + r.tick + 0.01 + (i % 40) * 0.002, {
            "type": "trade_execution", "trade_id": f"s{session}-{i}", "symbol": r.symbol,
            "price": float(r.price), "quantity": int(r.quantity), "buyer_id": r.buyer_id,
            "seller_id": r.seller_id, "aggressor": r.aggressor, "fee": 0.0}))
    shown = []
    for k, h in enumerate(news.head(ticks // NEWS_EVERY).itertuples(index=False)):
        tick = 60 + k * NEWS_EVERY
        if tick >= ticks - NEWS_WINDOW:
            break
        shown.append({"id": h.id, "symbol": h.symbol, "tone": h.tone, "tick": tick,
                      "headline": h.headline})
        msgs.append((base + tick + 0.5, {
            "type": "session_event", "event": "NEWS", "message": h.headline,
            "data": {"symbol": h.symbol, "headline": h.headline, "source": h.source,
                     "tick": tick, "id": h.id}}))
    msgs.sort(key=lambda m: m[0])
    desk = trades[(trades.buyer_id == "house_desk") | (trades.seller_id == "house_desk")]
    desk = desk.rename(columns={"quantity": "qty"}).assign(
        side=np.where(desk.buyer_id == "house_desk", 1, -1))
    return [(ts, json.dumps(m)) for ts, m in msgs], desk, pd.DataFrame(shown)


def run_seats(messages, seconds: float) -> float:
    """Serve the tape and run both seats; returns the stream's start (epoch)."""
    seeds = {seat: (300_000.0, {}) for seat in SEATS}
    marks = {}
    for _, p in messages:
        m = json.loads(p)
        if m.get("type") == "book_snapshot" and m["symbol"] not in marks:
            marks[m["symbol"]] = m["ref_price"]
    for seat in seeds:
        seeds[seat] = (300_000.0, {s: 20 for s in marks})
    url = f"ws://127.0.0.1:{PORT}"
    env = {**os.environ, "PYTHONUTF8": "1", "EXCHANGE_URL": url, "EXCHANGE_URLS": url,
           "LINK_FEED_URL": url, "ARENA_TOKEN": "rehearsal"}
    procs = []
    replay = SeatReplay(messages, seeds, 1.0)
    started = {}

    async def main():
        async def stream():
            await replay.ready.wait()
            started["t"] = time.time() + 2.0
            await replay.stream()
        server_task = asyncio.create_task(serve())
        await asyncio.sleep(1.0)
        for seat, module in SEATS.items():
            procs.append(subprocess.Popen([sys.executable, "-m", module], cwd=ROOT,
                                          env={**env, "TEAM_ID": seat},
                                          stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL))
        await stream()
        server_task.cancel()

    async def serve():
        import websockets
        async with websockets.serve(replay.handle, "127.0.0.1", PORT):
            await asyncio.Future()

    try:
        asyncio.run(main())
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(timeout=30)
    return started["t"]


def collect(since: float) -> dict[str, list[dict]]:
    OUT.mkdir(parents=True, exist_ok=True)
    journals = {}
    for path in sorted((ROOT / "logs").glob("midway_traders_trader_*")):
        if path.stat().st_mtime < since:
            continue
        if datetime.strptime(path.stem[-15:], "%Y%m%d_%H%M%S").timestamp() < since - 5:
            continue
        dest = OUT / path.name
        shutil.move(str(path), dest)
        if dest.suffix == ".jsonl":
            journals[dest.stem.split("_2026")[0].replace("midway_traders_", "")] = read(dest)
    return journals


def epoch(rec: dict) -> float:
    return datetime.fromisoformat(rec["ts"]).timestamp()


def score(journals, desk, shown, base_wall: float, session: int) -> dict:
    labels = desk_tells.label_tells(desk.assign(session=session))
    labels["truth"] = labels.y * labels.s                 # the block's side, 0 none
    labels["rule"] = [int(s * desk_tells.desk.RULE[(int(q), bool(r))])
                      for s, q, r in zip(labels.s, labels.q, labels.repeat)]
    orders = pd.DataFrame([
        {"seat": seat, "t": epoch(r) - base_wall, "symbol": r["symbol"],
         "signed": r["qty"] * (1 if r["side"] == "buy" else -1), "purpose": r["purpose"]}
        for seat, recs in journals.items() for r in recs if r["kind"] == "order"],
        columns=["seat", "t", "symbol", "signed", "purpose"])
    rows = []
    for r in labels.itertuples(index=False):
        o = orders[(orders.symbol == r.symbol) & (orders.t >= r.tick)
                   & (orders.t < r.tick + TELL_WINDOW)] if len(orders) else orders
        net = int(o.signed.sum()) if len(o) else 0
        rows.append({"tick": r.tick, "symbol": r.symbol, "qty": int(r.q), "rule": r.rule,
                     "truth": int(r.truth), "net": net,
                     "purposes": ",".join(sorted(set(o.purpose))) if len(o) else ""})
    t = pd.DataFrame(rows)
    viewed = t[t.net != 0]
    with_block = viewed[viewed.truth != 0]
    tells = {"tells_on_tape": int(len(t)),
             "with_a_view": int(len(viewed)),
             "view_on_a_tell_with_a_block": int(len(with_block)),
             "right": float((np.sign(with_block.net) == with_block.truth).mean())
             if len(with_block) else None,
             "view_matches_rule": float((np.sign(viewed.net) == viewed.rule).mean())
             if len(viewed) else None,
             "views_from": viewed.purposes.value_counts().to_dict()}
    nrows = []
    for h in shown.itertuples(index=False):
        # the window ends at the next headline in the same name, if sooner
        later = shown[(shown.symbol == h.symbol) & (shown.tick > h.tick)].tick
        end = min(h.tick + NEWS_WINDOW, later.min() if len(later) else np.inf)
        o = orders[(orders.symbol == h.symbol) & (orders.t >= h.tick)
                   & (orders.t < end)] if len(orders) else orders
        net = int(o.signed.sum()) if len(o) else 0
        want = {"positive": 1, "negative": -1}.get(h.tone, 0)
        nrows.append({"id": h.id, "tone": h.tone, "net": net, "orders": int(len(o)),
                      "right": bool(want and np.sign(net) == want)})
    n = pd.DataFrame(nrows)
    directional, neutral = n[n.tone != "neutral"], n[n.tone == "neutral"]
    reactions = [r["signal"].get("reaction_ms") for recs in journals.values() for r in recs
                 if r["kind"] == "order" and r.get("purpose") == "news entry"
                 and r.get("signal")]
    news = {"headlines": int(len(n)), "directional": int(len(directional)),
            "directional_right": float(directional.right.mean()) if len(directional) else None,
            "neutral": int(len(neutral)),
            "neutral_traded": float((neutral.orders > 0).mean()) if len(neutral) else None,
            "reaction_ms_median": float(np.median(reactions)) if reactions else None}
    tell_orders = [r for recs in journals.values() for r in recs
                   if r["kind"] == "order" and r.get("purpose") == "tell"]
    return {"tells": tells, "news": news, "tell_orders": len(tell_orders),
            "headline_rows": nrows}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--history", required=True)
    ap.add_argument("--headlines", required=True)
    ap.add_argument("--session", type=int, default=150)
    ap.add_argument("--ticks", type=int, default=900)
    args = ap.parse_args()
    base = 1_800_000_000.0
    messages, desk, shown = build_tape(args.history, args.headlines, args.session,
                                       args.ticks, base)
    print(f"tape: session {args.session}, {args.ticks} ticks, {len(messages)} messages, "
          f"{len(shown)} headlines", flush=True)
    since = time.time()
    start_wall = run_seats(messages, args.ticks)
    # tape time base - 2 s (SESSION_OPEN) was sent at start_wall
    base_wall = start_wall + 2.0
    journals = collect(since)
    report = score(journals, desk, shown, base_wall, args.session)
    report["session"], report["ticks"] = args.session, args.ticks
    (OUT / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "headline_rows"}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
