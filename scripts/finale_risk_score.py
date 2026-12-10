"""The finale block's risk-adjusted score for each of our seats.

    PYTHONPATH=engine:. python scripts/finale_risk_score.py <repo> <out.json> <tape.jsonl.gz>

The leaderboard snapshots every team's net worth every SEASON_SNAPSHOT_TICKS
ticks and scores the path with exchange.scoring.score_equity. We don't have
the venues' snapshots, so this rebuilds them from our journals: each seat's
net worth on every venue it traded (one state record about every 10 s per
venue), summed at the same 60-tick spacing, the way the P&L table in
POSTMORTEM.md sums a seat over its venues. The tick rate comes from the
recorded house tape. The laptop outage (15:33 to 15:46) has no records, so
the last value before it is held.
"""
import gzip
import json
import pathlib
import sys
from datetime import datetime, timedelta

from exchange import scoring

import finale_window as fw

SEATS = ("broker", "trader_1", "trader_2")


def ticks_per_second(tape: str) -> float:
    first = last = None
    with gzip.open(tape, "rt", encoding="utf-8") as f:
        for line in f:
            o = json.loads(line)
            if first is None:
                first = (o["ts"], o["tick"])
            last = (o["ts"], o["tick"])
    return (last[1] - first[1]) / (last[0] - first[0])


def venue_paths(repo: pathlib.Path, seat: str) -> dict[str, list[tuple[datetime, float]]]:
    """Net worth by venue. The traders' records call it net_worth, the
    broker's equity."""
    (path,) = fw.journals(repo, seat)
    out: dict[str, list] = {}
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        value = r.get("net_worth", r.get("equity")) if r["kind"] == "state" else None
        if value:
            out.setdefault(r["venue"], []).append((datetime.fromisoformat(r["ts"]), float(value)))
    return out


def monitor_pnl(repo: pathlib.Path, seat: str) -> float:
    """What the monitor showed at the end of the journal: each venue's last
    `pnl` (net worth against the first open the seat saw), summed. It counts
    shares granted at later opens, such as the team venues' 16:00:26 open."""
    (path,) = fw.journals(repo, seat)
    last = {}
    for r in fw.records(path):
        if r["kind"] == "state" and r.get("pnl") is not None:
            last[r["venue"]] = float(r["pnl"])
    return sum(last.values())


def sample(path, times):
    """The last record at or before each snapshot time."""
    snaps, i = [], 0
    for t in times:
        while i + 1 < len(path) and path[i + 1][0] <= t:
            i += 1
        snaps.append(path[i][1] if path[i][0] <= t else None)
    return snaps


def main() -> None:
    repo, out, tape = pathlib.Path(sys.argv[1]).resolve(), pathlib.Path(sys.argv[2]), sys.argv[3]
    rate = ticks_per_second(tape)
    step = timedelta(seconds=scoring._SNAPSHOT_TICKS / rate)
    start, end = fw.START, fw.END
    report = {"block": [start.isoformat(), end.isoformat()], "ticks_per_second": round(rate, 4),
              "snapshot_every_s": round(step.total_seconds(), 1), "seats": {}}
    times = []
    while start + step * len(times) <= end:
        times.append(start + step * len(times))
    for seat in SEATS:
        paths = venue_paths(repo, seat)
        by_venue = [sample(p, times) for p in paths.values()]
        assert all(v is not None for col in by_venue for v in col), f"{seat}: a venue has no record at the start"
        eq = [sum(col) for col in zip(*by_venue)]
        m = scoring.score_equity(eq)
        shown = monitor_pnl(repo, seat)
        report["seats"][seat] = {
            "venues": sorted(paths),
            "snapshots": m["snapshots"],
            "start": round(eq[0], 2), "end": round(eq[-1], 2),
            "cumulative_return": round(m["cumulative_return"], 6),
            "vol_per_snapshot": round(m["vol"], 8),
            "max_drawdown": round(m["max_drawdown"], 6),
            "risk_adjusted": round(m["risk_adjusted"], 4),
            "block_change": round(eq[-1] - eq[0], 2),
            "monitor_pnl_at_end": round(shown, 2),
            "monitor_pnl_outside_block": round(shown - (eq[-1] - eq[0]), 2),
        }
    report["team"] = {k: round(sum(x[k] for x in report["seats"].values()), 2)
                      for k in ("block_change", "monitor_pnl_at_end", "monitor_pnl_outside_block")}
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
