"""Score our Dec 3 journals against the recorded finale tape (house venue).

    python scripts/finale_tape_score.py <repo> <out.json> <finale_headlines_practice.csv> <tape.jsonl.gz> [<tape2> ...]

Tells: every house_desk tell on the tape (scripts/desk_tells.py's definition
and block label), and our two traders' net order side on the house venue over
the 8 ticks after it (the finale page's window). Headlines: every NEWS on the
tape, our net order side in the name from the headline to 60 s later (or the
next headline in the name), against the direction: the practice file's tone
where the headline is in it, and otherwise the sign of the mark's move over
the next 60 ticks when it moved more than MOVE_MIN.
"""
import csv, gzip, json, pathlib, sys
from datetime import datetime

import numpy as np
import pandas as pd

repo = pathlib.Path(sys.argv[1]).resolve()
sys.path[:0] = [str(repo), str(repo / "scripts")]
import desk_tells  # noqa: E402
from team import desk  # noqa: E402

TELL_WINDOW, NEWS_WINDOW, MOVE_MIN = 8, 60, 0.005
out_path, practice, tapes = pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]), sys.argv[4:]

ts_tick, marks, prints, news = [], [], [], []
for f in tapes:
    with gzip.open(f, "rt", encoding="utf-8") as fh:
        for line in fh:
            o = json.loads(line)
            m, tick = o["msg"], o["tick"]
            ts_tick.append((o["ts"], tick))
            if m["type"] == "book_snapshot":
                marks.append((tick, m["symbol"], m.get("ref_price") or m.get("mid_price")))
            elif m["type"] == "trade_execution" and "house_desk" in (m["buyer_id"], m["seller_id"]):
                prints.append({"session": 0, "tick": tick, "symbol": m["symbol"], "price": m["price"],
                               "qty": int(m["quantity"]), "buyer_id": m["buyer_id"],
                               "seller_id": m["seller_id"],
                               "side": 1 if m["buyer_id"] == "house_desk" else -1})
            elif m["type"] == "session_event" and m["event"] == "NEWS":
                d = m["data"]
                news.append({"tick": tick, "ts": o["ts"], "symbol": d["symbol"],
                             "id": d.get("id"), "headline": d["headline"]})
tt = np.array(sorted(ts_tick))
first_ts, last_ts = tt[0, 0], tt[-1, 0]
marks = pd.DataFrame(marks, columns=["tick", "symbol", "mark"]).groupby(["symbol", "tick"]).mark.last()


def tick_at(epoch):
    return np.interp(epoch, tt[:, 0], tt[:, 1])


# our orders on the house venue, by tape tick
orders = []
for path in sorted((repo / "logs").glob("midway_traders_trader_*_20261203_*.jsonl")):
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        if r.get("kind") != "order":
            continue
        e = datetime.fromisoformat(r["ts"]).timestamp()
        orders.append({"seat": r["seat"].replace("midway_traders_", ""), "venue": r["venue"],
                       "epoch": e, "in_tape": first_ts <= e <= last_ts, "tick": tick_at(e),
                       "symbol": r["symbol"], "signed": r["qty"] * (1 if r["side"] == "buy" else -1),
                       "purpose": r.get("purpose") or ""})
orders = pd.DataFrame(orders)
house = orders[(orders.venue == "feed") & orders.in_tape]

# ── tells
labels = desk_tells.label_tells(pd.DataFrame(prints))
labels["truth"] = labels.y * labels.s
labels["rule"] = [int(s * desk.RULE[(int(q), bool(r))]) for s, q, r in
                  zip(labels.s, labels.q, labels.repeat)]
rows = []
for r in labels.itertuples(index=False):
    o = house[(house.symbol == r.symbol) & (house.tick >= r.tick) & (house.tick < r.tick + TELL_WINDOW)]
    rows.append({"tick": int(r.tick), "symbol": r.symbol, "qty": int(r.q), "rule": r.rule,
                 "truth": int(r.truth), "net": int(o.signed.sum()),
                 "purposes": ",".join(sorted(set(o.purpose)))})
t = pd.DataFrame(rows)
blocked = t[t.truth != 0]
called = blocked[blocked.rule != 0]
viewed = t[t.net != 0]
vb = viewed[viewed.truth != 0]
tells = {
    "tells_on_tape": int(len(t)),
    "rule_on_the_live_tape": {"calls_with_a_block": int(len(called)),
                              "right": float((called.rule == called.truth).mean())},
    "follow_the_tell_live": float((blocked.truth == 1).mean()) if len(blocked) else None,
    "scored_moments": int(len(viewed)),
    "moments_matching_rule": float((np.sign(viewed.net) == viewed.rule).mean()) if len(viewed) else None,
    "moments_on_a_tell_with_a_block": int(len(vb)),
    "moments_right_vs_block": float((np.sign(vb.net) == vb.truth).mean()) if len(vb) else None,
    "moments_by_purpose": viewed.purposes.value_counts().to_dict(),
}

# ── headlines
prac = {r["headline"].strip().lower(): r["tone"]
        for r in csv.DictReader(open(practice, encoding="utf-8"))}
ours = {}
for path in sorted((repo / "logs").glob("midway_traders_trader_*_20261203_*.jsonl")):
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        if r.get("kind") == "news" and r.get("venue") == "feed":
            ours.setdefault(r["headline"], r)
nd = pd.DataFrame(news)
nrows = []
for h in nd.itertuples(index=False):
    later = nd[(nd.symbol == h.symbol) & (nd.tick > h.tick)].tick
    end = min(h.tick + NEWS_WINDOW, later.min() if len(later) else np.inf)
    o = house[(house.symbol == h.symbol) & (house.tick >= h.tick) & (house.tick < end)]
    path = marks.loc[h.symbol]
    p0 = path[path.index <= h.tick].iloc[-1]
    after = path[(path.index > h.tick) & (path.index <= h.tick + NEWS_WINDOW)]
    move = float(after.iloc[-1] / p0 - 1) if len(after) else 0.0
    peak = float((after / p0 - 1).abs().max()) if len(after) else 0.0
    tone = prac.get(h.headline.strip().lower())
    by_move = ("positive" if move > MOVE_MIN else "negative" if move < -MOVE_MIN else "neutral")
    truth = tone or by_move
    want = {"positive": 1, "negative": -1}.get(truth, 0)
    j = ours.get(h.headline, {})
    net = int(o.signed.sum())
    nrows.append({"id": h.id, "symbol": h.symbol, "headline": h.headline, "truth": truth,
                  "truth_from": "practice file" if tone else "60-tick move",
                  "move_60": round(move, 4), "max_abs_move_60": round(peak, 4),
                  "model": j.get("label"), "p": j.get("confidence"), "call": j.get("call"),
                  "traded": j.get("traded"), "read_ms": j.get("read_ms"),
                  "orders": int(len(o)), "net": net,
                  "right": bool(want and np.sign(net) == want)})
n = pd.DataFrame(nrows)
directional, neutral = n[n.truth != "neutral"], n[n.truth == "neutral"]
headlines = {
    "headlines_on_tape": int(len(n)),
    "directional": int(len(directional)),
    "directional_net_side_right": float(directional.right.mean()) if len(directional) else None,
    "neutral": int(len(neutral)),
    "neutral_traded": float((neutral.orders > 0).mean()) if len(neutral) else None,
    "model_label_matches_truth": float((n.model == n.truth).mean()),
    "read_ms_median": float(n.read_ms.dropna().median()) if n.read_ms.notna().any() else None,
}
report = {
    "tape": {"files": [pathlib.Path(f).name for f in tapes],
             "from": datetime.fromtimestamp(first_ts).isoformat(timespec="seconds"),
             "to": datetime.fromtimestamp(last_ts).isoformat(timespec="seconds"),
             "ticks": int(tt[-1, 1] - tt[0, 1])},
    "our_orders": {"all_venues": int(len(orders)),
                   "house_venue_in_tape_span": int(len(house)),
                   "by_seat": house.seat.value_counts().to_dict(),
                   "by_purpose": house.purpose.str.split(" ").str[0].value_counts().head(12).to_dict()},
    "tells": tells, "headlines": headlines, "headline_rows": nrows,
}
out_path.write_text(json.dumps(report, indent=2, default=str))
print(json.dumps({k: v for k, v in report.items() if k != "headline_rows"}, indent=2, default=str))
for r in nrows:
    print(f"{r['id']} {r['symbol']:5} {r['truth']:8} ({r['truth_from'][:5]}) move {r['move_60']:+.2%}"
          f"  model {r['model']} p={r['p']}  orders {r['orders']} net {r['net']:+d}  {'OK' if r['right'] else ''}")
