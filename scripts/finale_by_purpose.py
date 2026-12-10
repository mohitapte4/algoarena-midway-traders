"""Finale trading P&L (vs holding the grant) by order purpose, additive per purpose."""
import json, pathlib, re, sys
from collections import defaultdict
repo = pathlib.Path(sys.argv[1]).resolve()
FEES = {}
paths = sorted((repo / "logs").glob("midway_traders_*_20261203_*.jsonl"))
for p in paths:
    for line in open(p, encoding="utf-8"):
        r = json.loads(line)
        if r["kind"] == "event" and r.get("event") == "FEE_SCHEDULE" and r["data"].get("taker") is not None:
            FEES[r["venue"]] = (r["data"]["taker"], r["data"]["rebate"])
def group(purpose):
    p = (purpose or "").lower()
    p = re.sub(r"\s*\d+/\d+.*", "", p)          # starter 1/3 -> starter
    return p.split(":")[0].split(",")[0].strip() or "(none)"
out = {}
for p in paths:
    seat = p.name.split("midway_traders_")[1].split("_2026")[0]
    cash, inv, last = defaultdict(float), defaultdict(lambda: defaultdict(int)), {}
    n, notional, fees = defaultdict(int), defaultdict(float), defaultdict(float)
    for line in open(p, encoding="utf-8"):
        r = json.loads(line)
        if r["kind"] in ("order", "fill") and r.get("price"):
            last[(r["venue"], r["symbol"])] = r["price"]
        if r["kind"] != "fill":
            continue
        g, v, q, px = group(r.get("purpose")), r["venue"], r["qty"], r["price"]
        s = 1 if r["side"] == "buy" else -1
        t, rb = FEES.get(v, (0, 0))
        fee = q * px * (t if r.get("taker") else -rb)
        cash[g] += -s * q * px - fee
        inv[g][(v, r["symbol"])] += s * q
        n[g] += 1; notional[g] += q * px; fees[g] += fee
    rows = {}
    for g in cash:
        marked = sum(q * last.get(k, 0) for k, q in inv[g].items())
        rows[g] = {"fills": n[g], "notional": round(notional[g]), "fees": round(fees[g], 2),
                   "pnl": round(cash[g] + marked, 2)}
    out[seat] = dict(sorted(rows.items(), key=lambda kv: kv[1]["pnl"]))
    print(seat, "total", round(sum(x["pnl"] for x in rows.values())))
    for g, x in out[seat].items():
        print(f"   {g:22} fills {x['fills']:>5}  notional {x['notional']:>10,}  fees {x['fees']:>+8,.0f}  P&L {x['pnl']:>+9,.0f}")
json.dump(out, open(sys.argv[2], "w"), indent=2)
