#!/usr/bin/env python
"""
scripts/replay_seats.py — run our seats through a recorded session.

The Phase 4 and 5 reports want evidence of how the bot behaved through a
session's events, from scripts/replay_session.py. That script serves a
recording as a fake exchange for the dashboard. This wrapper uses its loader
(replay_session.load) to serve the same recording to our own seats, so they
receive the day's book, prints and events (flashes, halts, earnings, the IPO
book) in real time and write their logs and journals as they would live.

Three changes to what the seats receive, all needed for a fair run:
  * Our own prints are removed. The recording holds the fills our seats got
    that day; served back, the replayed seats would book them as their own.
  * Each seat is sent, once, the cash and positions it had at the start of
    that day (the BOOKS line its committed log wrote on connecting, house
    venue). The recording has no portfolio messages, and without one a seat
    treats itself as not yet funded and holds back its strategy.
  * The stream waits until every expected seat has connected.

What it cannot do: the recording is fixed, so orders are not matched and
nothing the seats send changes the market. Fills, cancels and quota answers
are not part of the replay; the live logs of the day have those.

    python scripts/replay_seats.py sessions/session_week07_..._market.jsonl.gz \\
        --port 8801 --seed midway_traders_trader_1=logs/...trader_1_20261113_152553.log ...
then start each seat with EXCHANGE_URL=EXCHANGE_URLS=LINK_FEED_URL=ws://127.0.0.1:8801.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import pathlib
import re
import sys
import tempfile

import websockets

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from replay_session import load  # noqa: E402

OURS = "midway_traders"
SEEDED = re.compile(r"BOOKS\s+seeded from venue \(leaderboard t(\d+)\): cash ([\d.]+), "
                    r"positions (.*)$")


def seed_from_log(path: str) -> tuple[float, dict[str, int]]:
    """Cash and positions from a seat log's BOOKS lines: the house venue's,
    which is the one with the longest-running tick counter."""
    best = None
    for line in open(path, encoding="utf-8", errors="replace"):
        m = SEEDED.search(line.rstrip())
        if not m:
            continue
        tick, cash, rest = int(m.group(1)), float(m.group(2)), m.group(3)
        positions = {}
        if rest.strip() != "none":
            for part in rest.split(","):
                sym, _, qty = part.strip().partition(" ")
                if sym and qty.lstrip("-").isdigit():
                    positions[sym] = int(qty)
        if best is None or tick > best[0]:
            best = (tick, cash, positions)
    if best is None:
        sys.exit(f"no BOOKS seeded line in {path}")
    return best[1], best[2]


def recording(path: str) -> list[tuple[float, str]]:
    """replay_session.load on the recording (unzipped to a temp file if .gz),
    without our own prints."""
    if path.endswith(".gz"):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8")
        with gzip.open(path, "rt", encoding="utf-8") as src:
            tmp.write(src.read())
        tmp.close()
        path = tmp.name
    kept = []
    for ts, payload in load(path):
        msg = json.loads(payload)
        if msg.get("type") == "trade_execution" and (
                str(msg.get("buyer_id", "")).startswith(OURS)
                or str(msg.get("seller_id", "")).startswith(OURS)):
            continue
        kept.append((ts, payload))
    return kept


def first_marks(messages: list[tuple[float, str]]) -> dict[str, float]:
    marks: dict[str, float] = {}
    for _, payload in messages:
        msg = json.loads(payload)
        if msg.get("type") == "book_snapshot":
            px = msg.get("ref_price") or msg.get("mid_price")
            if px and msg["symbol"] not in marks:
                marks[msg["symbol"]] = float(px)
    return marks


class SeatReplay:
    def __init__(self, messages, seeds: dict[str, tuple[float, dict[str, int]]],
                 speed: float) -> None:
        self.messages = messages
        self.seeds = seeds
        self.speed = speed
        self.marks = first_marks(messages)
        self.clients: dict = {}                    # ws -> seat id
        self.ready = asyncio.Event()

    def portfolio(self, seat: str) -> str:
        cash, positions = self.seeds[seat]
        worth = cash + sum(q * self.marks.get(s, 0.0) for s, q in positions.items())
        return json.dumps({"type": "portfolio_update", "team_id": seat, "cash": cash,
                           "positions": positions, "realized_pnl": 0.0,
                           "unrealized_pnl": 0.0, "total_fees_paid": 0.0,
                           "net_worth": worth})

    async def handle(self, ws) -> None:
        try:
            async for raw in ws:
                if ws in self.clients:
                    continue                       # orders and cancels: not matched
                try:
                    seat = json.loads(raw).get("team_id")
                except ValueError:
                    continue
                if seat:
                    self.clients[ws] = seat
                    print(f"  {seat} connected ({len(self.clients)}/{len(self.seeds)})",
                          flush=True)
                    if set(self.clients.values()) >= set(self.seeds):
                        self.ready.set()
        except websockets.exceptions.ConnectionClosed:
            pass
        finally:
            self.clients.pop(ws, None)

    async def stream(self) -> None:
        await self.ready.wait()
        await asyncio.sleep(2.0)                    # let the seats finish connecting
        for ws, seat in list(self.clients.items()):
            await ws.send(self.portfolio(seat))
        t0 = self.messages[0][0]
        start = asyncio.get_event_loop().time()
        for i, (ts, payload) in enumerate(self.messages):
            delay = (ts - t0) / self.speed - (asyncio.get_event_loop().time() - start)
            if delay > 0:
                await asyncio.sleep(delay)
            for ws in list(self.clients):
                try:
                    await ws.send(payload)
                except Exception:
                    self.clients.pop(ws, None)
            if i and i % 2000 == 0:
                print(f"  replayed {i}/{len(self.messages)}", flush=True)
        print("  replay finished", flush=True)
        await asyncio.sleep(5.0)

    async def run(self, port: int) -> None:
        span = self.messages[-1][0] - self.messages[0][0]
        print(f"  {len(self.messages)} messages, {span / 60:.1f} min, speed x{self.speed:g}, "
              f"ws://127.0.0.1:{port}, waiting for {sorted(self.seeds)}", flush=True)
        async with websockets.serve(self.handle, "127.0.0.1", port):
            await self.stream()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("file")
    ap.add_argument("--port", type=int, default=8801)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--seed", action="append", default=[], metavar="SEAT=LOG",
                    help="a seat to wait for, and the live log its start-of-day "
                         "cash and positions are read from")
    args = ap.parse_args()
    seeds = {}
    for item in args.seed:
        seat, _, log = item.partition("=")
        seeds[seat] = seed_from_log(log)
    messages = recording(args.file)
    asyncio.run(SeatReplay(messages, seeds, args.speed).run(args.port))


if __name__ == "__main__":
    main()
