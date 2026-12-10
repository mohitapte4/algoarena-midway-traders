"""What the finale scripts share: the block, the journals, the venue fees and
the block's trading P&L.

The block runs from just after the 13:10:17 open (each venue grants its
shares there; before it a seat shows a 100,000 placeholder) to 16:00, before
the team venues open the next session at 16:00:26 and grant again.
"""
import json
import pathlib
from collections import defaultdict
from datetime import datetime

START = datetime.fromisoformat("2026-12-03T13:10:30-06:00")
END = datetime.fromisoformat("2026-12-03T16:00:00-06:00")


def journals(repo, seat="*"):
    return sorted(pathlib.Path(repo, "logs").glob(f"midway_traders_{seat}_20261203_*.jsonl"))


def seat_of(path):
    return path.name.split("midway_traders_")[1].split("_2026")[0]


def records(path):
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        r["dt"] = datetime.fromisoformat(r["ts"])
        yield r


def venue_fees(repo):
    """venue -> (taker, rebate). The broker's FEE_SCHEDULE events carry no
    data, so the rates come from the traders' journals."""
    fees = {}
    for path in journals(repo):
        for r in records(path):
            if r["kind"] == "event" and r.get("event") == "FEE_SCHEDULE" and r["data"].get("taker") is not None:
                fees[r["venue"]] = (r["data"]["taker"], r["data"]["rebate"])
    return fees


def block_trading(path, fees, key):
    """One seat's trading P&L over the block, against holding its grant,
    split by key(fill) (the venue, or the order's purpose).

    P&L = the cash from the block's fills (fees included: the taker rate on a
    taker fill, minus the rebate on a maker fill)
        + the inventory our fills had built by END, marked at END
        - the inventory they had built by START, marked at START.
    Inventory is rebuilt from every fill since the seat connected, so it is
    the position against the grant: selling granted shares makes it negative.
    It is not the state line's `traded`, which leaves sales of granted shares
    out. Marks are our own prices in the name on that venue (fill or order,
    both at the touch): at START the first one at or after it, at END the last
    one at or before it. The parts add up to the seat's total.
    """
    cash = defaultdict(float)
    inv = defaultdict(int)                       # (group, venue, symbol) -> shares
    at_start = None
    first_after, last_before_end, last_before_start = {}, {}, {}
    stats = defaultdict(lambda: {"fills": 0, "taker_fills": 0, "notional": 0.0, "fees": 0.0,
                                 "fills_before": 0, "fills_after": 0})
    for r in records(path):
        if at_start is None and r["dt"] >= START:
            at_start = dict(inv)
        if r["kind"] in ("order", "fill") and r.get("price"):
            name = (r["venue"], r["symbol"])
            if r["dt"] < START:
                last_before_start[name] = r["price"]
            elif r["dt"] <= END:
                first_after.setdefault(name, r["price"])
                last_before_end[name] = r["price"]
        if r["kind"] != "fill" or r["dt"] > END:
            if r["kind"] == "fill":
                stats[key(r)]["fills_after"] += 1
            continue
        g, q, px = key(r), r["qty"], r["price"]
        side = 1 if r["side"] == "buy" else -1
        inv[(g, r["venue"], r["symbol"])] += side * q
        if r["dt"] < START:
            stats[g]["fills_before"] += 1
            continue
        taker, rebate = fees.get(r["venue"], (0.0, 0.0))
        fee = q * px * (taker if r.get("taker") else -rebate)
        cash[g] -= side * q * px + fee
        s = stats[g]
        s["fills"] += 1
        s["taker_fills"] += bool(r.get("taker"))
        s["notional"] += q * px
        s["fees"] += fee
    at_start = at_start or {}
    pnl = defaultdict(float, cash)
    for (g, v, sym), q in inv.items():
        pnl[g] += q * last_before_end.get((v, sym), last_before_start.get((v, sym), 0.0))
    for (g, v, sym), q in at_start.items():
        pnl[g] -= q * first_after.get((v, sym), last_before_start.get((v, sym), 0.0))
    out = {}
    for g in sorted(set(stats) | set(pnl)):
        s = stats[g]
        out[g] = {"fills": s["fills"], "taker_fills": s["taker_fills"],
                  "notional": round(s["notional"], 2), "fees": round(s["fees"], 2),
                  "trading_pnl": round(pnl[g], 2),
                  "fills_outside_block": s["fills_before"] + s["fills_after"]}
    return out
