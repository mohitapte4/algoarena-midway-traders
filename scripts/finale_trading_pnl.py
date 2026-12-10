"""Split the finale P&L into what our trades made and what the opening grant drifted.

    python finale_trading_pnl.py <repo> <out.json>

Trading P&L per seat and venue: the cash our fills moved, plus the inventory
they left (the state line's `traded`) marked at the last price we saw in the
name on that venue (fill or order price, both at the touch), less fees at the
venue's FEE_SCHEDULE: taker rate on taker fills, minus the rebate on
maker fills.
Grant drift = the seat's P&L against the open minus trading P&L.
"""
import json, pathlib, sys
from collections import defaultdict
from datetime import datetime

repo, out = pathlib.Path(sys.argv[1]).resolve(), pathlib.Path(sys.argv[2])
VENUE_FEES = {}            # venue -> (taker, rebate); the broker's events carry no data
for path in sorted((repo / "logs").glob("midway_traders_*_20261203_*.jsonl")):
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        if r["kind"] == "event" and r.get("event") == "FEE_SCHEDULE" and r["data"].get("taker") is not None:
            VENUE_FEES[r["venue"]] = (r["data"]["taker"], r["data"]["rebate"])
rows = {}
for path in sorted((repo / "logs").glob("midway_traders_*_20261203_*.jsonl")):
    seat = path.name.split("midway_traders_")[1].split("_2026")[0]
    fees, cash, inv, last_px = {}, defaultdict(float), defaultdict(lambda: defaultdict(int)), {}
    notional, n_fills, taker_n, fee_paid = defaultdict(float), defaultdict(int), defaultdict(int), defaultdict(float)
    last_state = {}
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        v = r.get("venue")
        if r["kind"] == "event" and r.get("event") == "FEE_SCHEDULE" and v in VENUE_FEES:
            fees[v] = VENUE_FEES[v]
        elif r["kind"] in ("order", "fill") and r.get("price"):
            last_px[(v, r["symbol"])] = r["price"]
        if r["kind"] == "fill":
            q, px = r["qty"], r["price"]
            sign = 1 if r["side"] == "buy" else -1
            cash[v] -= sign * q * px
            inv[v][r["symbol"]] += sign * q
            taker, rebate = fees.get(v, (0.0, 0.0))
            fee = q * px * (taker if r.get("taker") else -rebate)   # a maker earns the rebate
            cash[v] -= fee
            fee_paid[v] += fee
            notional[v] += q * px
            n_fills[v] += 1
            taker_n[v] += bool(r.get("taker"))
        elif r["kind"] == "state" and v:
            last_state[v] = r
    for v, st in sorted(last_state.items()):
        if st.get("pnl") is None:
            continue
        held = inv[v]
        marked = sum(q * last_px.get((v, s), 0.0) for s, q in held.items())
        trading = cash[v] + marked
        rows[(seat, v)] = {
            "seat": seat, "venue": v, "fills": n_fills[v], "taker_fills": taker_n[v],
            "traded_notional": round(notional[v], 2), "fees": round(fee_paid[v], 2),
            "trading_pnl": round(trading, 2), "pnl_vs_open": st["pnl"],
            "grant_drift": round(st["pnl"] - trading, 2),
            "end_inventory_matches_state": {s: q for s, q in held.items() if q} ==
                                           {s: q for s, q in (st.get("traded") or {}).items() if q},
            "fee_schedule": fees.get(v)}
res = list(rows.values())
total = {k: round(sum(r[k] for r in res), 2) for k in ("fills", "traded_notional", "fees", "trading_pnl",
                                                       "pnl_vs_open", "grant_drift")}
out.write_text(json.dumps({"rows": res, "total": total}, indent=2))
print(f"{'seat':9} {'venue':10} {'fills':>5} {'taker':>5} {'notional':>11} {'fees':>8} {'trading':>9} {'vs open':>9} {'grant':>9} inv-ok fees")
for r in res:
    print(f"{r['seat']:9} {r['venue']:10} {r['fills']:>5} {r['taker_fills']:>5} {r['traded_notional']:>11,.0f} {r['fees']:>8,.0f} "
          f"{r['trading_pnl']:>+9,.0f} {r['pnl_vs_open']:>+9,.0f} {r['grant_drift']:>+9,.0f} {str(r['end_inventory_matches_state']):5} {r['fee_schedule']}")
print("total", total)
