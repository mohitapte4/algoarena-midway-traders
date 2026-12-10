"""The finale block's risk-adjusted score for each of our seats.

    PYTHONPATH=engine:. python scripts/finale_risk_score.py <tape.jsonl.gz> [out.json]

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

ROOT = pathlib.Path(__file__).resolve().parent.parent
# From just after the 13:10:17 open (each venue grants its shares there; before
# it a seat shows a 100,000 placeholder) to 16:00, before the next session opens.
BLOCK = ("2026-12-03T13:10:30-06:00", "2026-12-03T16:00:00-06:00")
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


def venue_paths(seat: str) -> dict[str, list[tuple[datetime, float]]]:
    """Net worth by venue. The traders' records call it net_worth, the
    broker's equity."""
    (path,) = (ROOT / "logs").glob(f"midway_traders_{seat}_20261203_*.jsonl")
    out: dict[str, list] = {}
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        value = r.get("net_worth", r.get("equity")) if r["kind"] == "state" else None
        if value:
            out.setdefault(r["venue"], []).append((datetime.fromisoformat(r["ts"]), float(value)))
    return out


def sample(path, times):
    """The last record at or before each snapshot time."""
    snaps, i = [], 0
    for t in times:
        while i + 1 < len(path) and path[i + 1][0] <= t:
            i += 1
        snaps.append(path[i][1] if path[i][0] <= t else None)
    return snaps


def main() -> None:
    tape = sys.argv[1]
    out = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "results/finale/finale_risk_score.json"
    rate = ticks_per_second(tape)
    step = timedelta(seconds=scoring._SNAPSHOT_TICKS / rate)
    start, end = (datetime.fromisoformat(x) for x in BLOCK)
    report = {"block": BLOCK, "ticks_per_second": round(rate, 4),
              "snapshot_every_s": round(step.total_seconds(), 1), "seats": {}}
    times = []
    while start + step * len(times) <= end:
        times.append(start + step * len(times))
    for seat in SEATS:
        paths = venue_paths(seat)
        by_venue = [sample(p, times) for p in paths.values()]
        assert all(v is not None for col in by_venue for v in col), f"{seat}: a venue has no record at 13:00"
        eq = [sum(col) for col in zip(*by_venue)]
        m = scoring.score_equity(eq)
        report["seats"][seat] = {
            "venues": sorted(paths),
            "snapshots": m["snapshots"],
            "start": round(eq[0], 2), "end": round(eq[-1], 2),
            "cumulative_return": round(m["cumulative_return"], 6),
            "vol_per_snapshot": round(m["vol"], 8),
            "max_drawdown": round(m["max_drawdown"], 6),
            "risk_adjusted": round(m["risk_adjusted"], 4),
        }
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
