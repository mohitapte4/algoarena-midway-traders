#!/usr/bin/env python
"""
scripts/phase4_evidence.py — the Phase 4 replay evidence, as tables.

    python scripts/phase4_evidence.py

Reads the two replays scripts/replay_seats.py wrote (results/phase4/replay_week07
and replay_week08: each seat's journal and text log), the recordings they were
replayed from (sessions/), and our live logs of those days (logs/), and writes
results/phase4/replay_evidence.md and .json:

  Session 7: every FLASH on the tape, the first order each replayed seat sent
             in that name after it and how long that took, next to what the
             live seats did on Nov 13.
  Session 8: the LUNA bookbuild (the indication, its timing), and every link
             order: the leader's move behind it, and whether the follower's
             mark on the tape then moved the way the order bet, within the
             link's lag plus two ticks.

Journal times are the replay's wall clock. They are mapped to tape time with
the offset between the first matching session event in the journal and on
the tape, so the tables use the day's clock.
"""

from __future__ import annotations

import bisect
import gzip
import json
import pathlib
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from team.journal import read  # noqa: E402

CT = timezone(timedelta(hours=-6))
OUT = ROOT / "results" / "phase4"
TAPES = {7: "sessions/session_week07_20261113_214028_market.jsonl.gz",
         8: "sessions/session_week08_20261120_214022_market.jsonl.gz"}
LIVE = {7: ["logs/midway_traders_trader_1_20261113_152553.log",
            "logs/midway_traders_trader_2_20261113_152556.log"],
        8: ["logs/midway_traders_trader_1_20261120_152141.log",
            "logs/midway_traders_trader_2_20261120_152146.log"]}


def tape(path: str) -> list[dict]:
    with gzip.open(ROOT / path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def hhmmss(ts: float) -> str:
    return datetime.fromtimestamp(ts, CT).strftime("%H:%M:%S")


def journals(folder: pathlib.Path) -> dict[str, list[dict]]:
    out = {}
    for path in sorted(folder.glob("*.jsonl")):
        recs = read(path)
        if recs:
            out[recs[0]["seat"].replace("midway_traders_", "")] = recs
    return out


def epoch(rec: dict) -> float:
    return datetime.fromisoformat(rec["ts"]).timestamp()


def offset(recs: list[dict], events: list[tuple[float, str]], name: str) -> float:
    """journal time minus tape time, from the first `name` event in both."""
    j = next(epoch(r) for r in recs if r["kind"] == "event" and r.get("event") == name)
    t = next(ts for ts, e in events if e == name)
    return j - t


def marks(records: list[dict]) -> dict[str, tuple[list[float], list[float]]]:
    out: dict[str, tuple[list, list]] = defaultdict(lambda: ([], []))
    for r in records:
        m = r["msg"]
        if m.get("type") == "book_snapshot":
            px = m.get("ref_price") or m.get("mid_price")
            if px:
                out[m["symbol"]][0].append(float(r["ts"]))
                out[m["symbol"]][1].append(float(px))
    return out


def mark_at(series, ts: float) -> float | None:
    times, values = series
    i = bisect.bisect_right(times, ts) - 1
    return values[i] if i >= 0 else None


def live_flash_reactions(paths: list[str]) -> dict[str, list[tuple[int, str, str]]]:
    """seat -> [(seconds of day, symbol, 'N ms' or 'no order')] from the live logs."""
    out: dict[str, list] = {}
    for p in paths:
        seat = re.search(r"(trader_\d)", p).group(1)
        rows = out.setdefault(seat, [])
        for line in open(ROOT / p, encoding="utf-8", errors="replace"):
            m = re.match(r"(\d\d):(\d\d):(\d\d)\s+INFO\s+FLASH\s+([A-Z]+) ([+-][\d.]+)%", line)
            if m:
                h, mi, se = map(int, m.group(1, 2, 3))
                rows.append([h * 3600 + mi * 60 + se, m.group(4), "no order"])
            m = re.match(r"\d\d:\d\d:\d\d\s+INFO\s+FLASH\s+([A-Z]+) order (\d+) ms", line)
            if m and rows and rows[-1][1] == m.group(1):
                rows[-1][2] = f"{m.group(2)} ms"
    return out


def live_lookup(live, seat: str, ts: float, symbol: str) -> str:
    """The live seat's line for a tape flash, within 5 s (the clocks differ by 1-2 s)."""
    t = datetime.fromtimestamp(ts, CT)
    sec = t.hour * 3600 + t.minute * 60 + t.second
    for when_, sym, what in live.get(seat, []):
        if sym == symbol and abs(when_ - sec) <= 5:
            return what
    return "not connected"


def broker_flash(folder: pathlib.Path, ev_wall: float | None, symbol: str) -> str:
    """The replayed broker's flash order (or why not) from its text log."""
    if ev_wall is None:
        return "event not seen"
    log = next(folder.glob("midway_traders_broker_*.log"))
    for line in open(log, encoding="utf-8", errors="replace"):
        m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d{3}) .*FLASH (\S+) (.*)$", line)
        if not m or m.group(3).rstrip(":") != symbol:
            continue
        wall = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(
            microsecond=int(m.group(2)) * 1000).astimezone().timestamp()
        if 0 <= wall - ev_wall <= 5 and any(k in m.group(4) for k in ("maker", "no room",
                                                                     "not sent")):
            text = m.group(4)
            if "maker" in text:
                side_qty = text.split(" (maker)")[0]
                ms = re.search(r"(\d+) ms", text).group(1)
                return f"{side_qty} after {ms} ms"
            if "not sent" in text:
                return f"{text.split(' not sent')[0]}: refused by its risk gate (exposure)"
            return "no room (exposure limit): quotes pulled"
    return "no order"


def session7(md: list[str], data: dict) -> None:
    recs = tape(TAPES[7])
    events = [(r["ts"], r["msg"].get("event")) for r in recs
              if r["msg"].get("type") == "session_event"]
    flashes = [(r["ts"], r["msg"]["data"]) for r in recs
               if r["msg"].get("type") == "session_event" and r["msg"].get("event") == "FLASH"]
    seats = journals(OUT / "replay_week07")
    live = live_flash_reactions(LIVE[7])
    rows = []
    for ts, d in flashes:
        row = {"tape": hhmmss(ts), "symbol": d["symbol"], "pct": d["pct"]}
        for seat, recs_j in seats.items():
            off = offset(recs_j, events, "FLASH")
            ev = next((epoch(r) for r in recs_j if r["kind"] == "event"
                       and r.get("event") == "FLASH" and abs(epoch(r) - off - ts) < 3), None)
            if seat == "broker":
                row[seat] = broker_flash(OUT / "replay_week07", ev, d["symbol"])
                continue
            order = next((r for r in recs_j if r["kind"] == "order"
                          and r.get("symbol") == d["symbol"] and ev is not None
                          and 0 <= epoch(r) - ev <= 5), None)
            row[seat] = (f"{order['side']} {order['qty']} @ {order['price']} after "
                         f"{(epoch(order) - ev) * 1000:.0f} ms" if order else
                         ("no order" if ev is not None else "event not seen"))
        for seat in ("trader_1", "trader_2"):
            row[f"live {seat}"] = live_lookup(live, seat, ts, d["symbol"])
        rows.append(row)
    data["session7_flashes"] = rows
    cols = list(rows[0])
    md += ["## Session 7 (Nov 13): every flash on the tape", "",
           "| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    md += ["| " + " | ".join(str(r[c]) for c in cols) + " |" for r in rows]
    acted = {s: sum(" ms" in r[s] for r in rows) for s in seats}
    md += ["", "Replay: an order within 5 s on " + ", ".join(f"{s} {n}/{len(rows)}"
                                                         for s, n in acted.items()) + ".", ""]
    data["session7_acted"] = acted


def session8(md: list[str], data: dict) -> None:
    recs = tape(TAPES[8])
    events = [(r["ts"], r["msg"].get("event")) for r in recs
              if r["msg"].get("type") == "session_event"]
    series = marks(recs)
    seats = journals(OUT / "replay_week08")
    md += ["## Session 8 (Nov 20): the LUNA bookbuild and the link orders", ""]
    ipo_open = next(ts for ts, e in events if e == "IPO_OPEN")
    for seat in seats:
        log = next((OUT / "replay_week08").glob(f"midway_traders_{seat}_*.log"))
        bid = next((line.strip() for line in open(log, encoding="utf-8")
                    if "IPO    LUNA: indicate" in line), "no indication")
        md.append(f"- {seat}: IPO_OPEN on the tape at {hhmmss(ipo_open)}; replayed seat: "
                  f"`{bid[:90]}`")
        data.setdefault("session8_luna", {})[seat] = bid
    md.append("")
    lag = {"GOOGL": 6, "AMZN": 8, "TSLA": 4}
    rows, summary = [], {}
    for seat, recs_j in seats.items():
        off = offset(recs_j, events, "CALENDAR_EVENT")
        links = [r for r in recs_j if r["kind"] == "order" and r.get("purpose") == "link"]
        right = judged = 0
        for r in links:
            t = epoch(r) - off
            s = series.get(r["symbol"])
            if not s:
                continue
            now, later = mark_at(s, t), mark_at(s, t + lag.get(r["symbol"], 6) + 2)
            if now is None or later is None or later == now:
                continue
            judged += 1
            ok = (later > now) == (r["side"] == "buy")
            right += ok
            if len(rows) < 12:
                sig = r.get("signal") or {}
                rows.append({"seat": seat, "tape": hhmmss(t), "order": f"{r['side']} {r['qty']} "
                             f"{r['symbol']} @ {r['price']}", "leader": sig.get("leader"),
                             "leader move (bp)": sig.get("leader_move_bp"),
                             "follower mark then": f"{now:.3f} -> {later:.3f}",
                             "right": "yes" if ok else "no"})
        summary[seat] = {"link_orders": len(links), "judged": judged, "right": right,
                         "share": right / judged if judged else None}
    data["session8_links"] = summary
    md += ["Link orders in the replay, and whether the follower's mark on the tape moved "
           "the way the order bet within the lag plus two ticks (moves of zero are not "
           "counted):", ""]
    md += [f"- {s}: {v['link_orders']} link orders, {v['right']}/{v['judged']} right "
           f"({(v['share'] or 0):.0%})" for s, v in summary.items()]
    if rows:
        cols = list(rows[0])
        md += ["", "The first link orders:", "", "| " + " | ".join(cols) + " |",
               "|" + "---|" * len(cols)]
        md += ["| " + " | ".join(str(r[c]) for c in cols) + " |" for r in rows]
    md.append("")


def main() -> int:
    md = ["# Phase 4 replay evidence", "",
          "Produced by `scripts/phase4_evidence.py` from the replays in `results/phase4/` "
          "(run with `scripts/replay_seats.py`, which serves the recording through "
          "`scripts/replay_session.py`'s loader). Times are tape time, Chicago.", ""]
    data: dict = {}
    session7(md, data)
    session8(md, data)
    (OUT / "replay_evidence.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    (OUT / "replay_evidence.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    sys.exit(main())
