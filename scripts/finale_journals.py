"""The Dec 3 finale from our own journals: uptime, futures, P&L, headlines.

    python scripts/finale_journals.py <repo> <out.json> <finale_headlines_practice.csv>

Block: finale_window (13:10:30 to 16:00 CT). Uptime: a seat writes a state line
for each venue about every 10 s while connected, so any gap over GAP_SEC
between two lines (or at either end of the block) counts as down time.
Counting 10 s slots instead undercounts: the broker's lines come every
10.1 s, which leaves empty slots while it is connected. Headlines: every NEWS a seat saw on the house venue
("feed"), our two traders' net order side in the name over the next 60 s,
against the tone of the practice file's template for that headline
(company names, numbers, places and ordinals replaced), or, for the few
with no template, our reading of the headline (READING below).
"""
import csv, json, pathlib, re, sys
from collections import defaultdict
from datetime import datetime

import numpy as np

import finale_window as fw

repo, out = pathlib.Path(sys.argv[1]).resolve(), pathlib.Path(sys.argv[2])
practice = pathlib.Path(sys.argv[3])
OPEN, CLOSE = fw.START.timestamp(), fw.END.timestamp()
NEWS_WINDOW = 60.0
GAP_SEC = 25.0
# house headlines with no practice template: our reading, not a label we were given
READING = {
    "Tesla doubles flagship device capacity on strong demand": "positive",
    "NVIDIA ad platform available in 9 more languages": "neutral",
    "Amazon gains as Microsoft picks it for 2028 consumer app rollout": "positive",
    "Microsoft fails to win approval for flagship device in Japan": "negative",
    "Tesla to release Q3 figures before the bell on Thursday": "neutral",
}
NAMES = (r"\b(apple|aapl|microsoft|msft|nvidia|nvda|tesla|tsla|amazon|amzn|alphabet|googl|google"
         r"|meta|netflix|nflx|amd|intel|intc|orca|vlta|luna)\b")
PLACES = (r"\b(dublin|austin|tokyo|london|singapore|chicago|berlin|paris|seoul|toronto|japan"
          r"|europe|brazil|india|china|germany|mexico|korea|canada)\b")


def template(h: str) -> str:
    h = re.sub(NAMES, "<co>", h.lower())
    h = re.sub(r"\$?\d[\d,.]*\s*(%|bps|billion|million)?", "<n>", h)
    h = re.sub(r"\b(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)\b", "<ord>", h)
    h = re.sub(r"\bq[1-4]\b", "<q>", h)
    return re.sub(r"\s+", " ", re.sub(PLACES, "<place>", h)).strip()


tones = {}
for r in csv.DictReader(open(practice, encoding="utf-8")):
    tones.setdefault(template(r["headline"]), set()).add(r["tone"])

recs = defaultdict(list)
for path in sorted((repo / "logs").glob("midway_traders_*_20261203_*.jsonl")):
    seat = path.name.split("midway_traders_")[1].split("_2026")[0]
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        r["t"] = datetime.fromisoformat(r["ts"]).timestamp()
        recs[seat].append(r)

report = {"uptime": {}, "pnl": {}, "futures": {}, "kill_or_stop": {}}
for seat, rs in recs.items():
    by_venue = defaultdict(list)
    for r in rs:
        if r["kind"] == "state" and OPEN <= r["t"] <= CLOSE and r.get("venue"):
            by_venue[r["venue"]].append(r["t"])
    up = {}
    for v, t in sorted(by_venue.items()):
        edges = [OPEN] + t + [CLOSE]
        down = sum(b - a for a, b in zip(edges, edges[1:]) if b - a > GAP_SEC)
        up[v] = round(1 - down / (CLOSE - OPEN), 4)
    report["uptime"][seat] = up
    path = defaultdict(list)
    for r in rs:
        if r["kind"] == "state" and r.get("venue") and r.get("pnl") is not None:
            path[r["venue"]].append((r["t"], r["pnl"], r.get("net_worth"), r.get("start_net_worth")))
    pnl = {}
    for v, p in sorted(path.items()):
        p = [x for x in p if OPEN <= x[0] <= CLOSE]
        if not p:
            continue
        series = np.array([x[1] for x in p])
        peak = np.maximum.accumulate(series)
        pnl[v] = {"start_net_worth": p[0][3], "end_pnl": round(float(series[-1]), 2),
                  "min_pnl": round(float(series.min()), 2), "max_pnl": round(float(series.max()), 2),
                  "max_drawdown_usd": round(float((peak - series).max()), 2)}
    report["pnl"][seat] = pnl
    fut = [r for r in rs if r["kind"] in ("order", "fill") and r.get("symbol") == "ARENA10"]
    report["futures"][seat] = {"orders": sum(r["kind"] == "order" for r in fut),
                               "fills": sum(r["kind"] == "fill" for r in fut)}
    report["kill_or_stop"][seat] = sorted({k for r in rs if r["kind"] == "state"
                                           for k in ("kill", "stopped", "halted")
                                           if (r.get("risk") or {}).get(k)})

# headlines on the house venue, scored from the journals for the whole block
orders = [r for s in ("trader_1", "trader_2") for r in recs[s]
          if r["kind"] == "order" and r.get("venue") == "feed"]
seen = {}
for s in ("trader_1", "trader_2"):
    for r in recs[s]:
        if r["kind"] == "news" and r.get("venue") == "feed":
            if r["headline"] not in seen or r["t"] < seen[r["headline"]]["t"]:
                seen[r["headline"]] = r
rows = []
for h, r in sorted(seen.items(), key=lambda kv: kv[1]["t"]):
    tpl = tones.get(template(h))
    truth, src = (next(iter(tpl)), "practice template") if tpl else (READING.get(h), "our reading")
    later = [x["t"] for x in seen.values() if x["symbol"] == r["symbol"] and x["t"] > r["t"]]
    end = min([r["t"] + NEWS_WINDOW] + later)
    o = [x for x in orders if x["symbol"] == r["symbol"] and r["t"] - 1 <= x["t"] < end]
    net = sum(x["qty"] * (1 if x["side"] == "buy" else -1) for x in o)
    want = {"positive": 1, "negative": -1}.get(truth, 0)
    rows.append({"time": r["ts"][11:19], "symbol": r["symbol"], "headline": h, "truth": truth,
                 "truth_from": src, "model": r["label"], "p": round(r["confidence"], 3),
                 "orders": len(o), "net": net, "read_ms": r.get("read_ms"),
                 "right": bool(want and np.sign(net) == want)})
directional = [x for x in rows if x["truth"] in ("positive", "negative")]
neutral = [x for x in rows if x["truth"] == "neutral"]
report["headlines"] = {
    "headlines": len(rows), "directional": len(directional),
    "directional_traded": sum(x["orders"] > 0 for x in directional),
    "directional_net_side_right": round(float(np.mean([x["right"] for x in directional])), 4),
    "neutral": len(neutral), "neutral_traded": sum(x["orders"] > 0 for x in neutral),
    "model_matches_truth": sum(x["model"] == x["truth"] for x in rows),
    "truth_from_template": sum(x["truth_from"] == "practice template" for x in rows),
    "read_ms_median": float(np.median([x["read_ms"] for x in rows if x["read_ms"] is not None])),
}
report["headline_rows"] = rows
all_news = {}
for s in ("trader_1", "trader_2"):
    for r in recs[s]:
        if r["kind"] == "news":
            all_news.setdefault(r["headline"], r["label"])
matched = [(h, lab) for h, lab in all_news.items() if template(h) in tones]
report["model_vs_templates_all_venues"] = {
    "headlines": len(all_news), "with_a_template": len(matched),
    "model_matches": sum(lab in tones[template(h)] for h, lab in matched)}
out.write_text(json.dumps(report, indent=2))
print(json.dumps({k: v for k, v in report.items() if k != "headline_rows"}, indent=2))
for x in rows:
    print(f"{x['time']} {x['symbol']:5} {x['truth']:8} ({x['truth_from'][:5]}) model {x['model']:8} "
          f"p={x['p']:.2f} orders {x['orders']} net {x['net']:+d} {'OK' if x['right'] else ''}  {x['headline'][:48]}")
