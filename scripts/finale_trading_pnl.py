"""What our fills made over the finale block, against holding the grant.

    python scripts/finale_trading_pnl.py <repo> <out.json>

Per seat and venue, over the block in finale_window (13:10:30 to 16:00):
the cash from the block's fills, plus the inventory they leave marked at the
end of the block, less the inventory carried in marked at its start, with
each venue's fees (finale_window.block_trading has the details). Fills before
or after the block are counted but left out of the P&L.
"""
import json
import pathlib
import sys

import finale_window as fw


def main() -> None:
    repo, out = pathlib.Path(sys.argv[1]).resolve(), pathlib.Path(sys.argv[2])
    fees = fw.venue_fees(repo)
    rows = []
    for path in fw.journals(repo):
        seat = fw.seat_of(path)
        for venue, x in fw.block_trading(path, fees, key=lambda r: r["venue"]).items():
            rows.append({"seat": seat, "venue": venue, **x, "fee_schedule": fees.get(venue)})
    keys = ("fills", "taker_fills", "notional", "fees", "trading_pnl", "fills_outside_block")
    by_seat = {s: {k: round(sum(r[k] for r in rows if r["seat"] == s), 2) for k in keys}
               for s in sorted({r["seat"] for r in rows})}
    total = {k: round(sum(r[k] for r in rows), 2) for k in keys}
    report = {"block": [fw.START.isoformat(), fw.END.isoformat()],
              "rows": rows, "by_seat": by_seat, "total": total}
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{'seat':9} {'venue':10} {'fills':>5} {'out':>4} {'notional':>11} {'fees':>8} {'trading':>9}")
    for r in rows:
        print(f"{r['seat']:9} {r['venue']:10} {r['fills']:>5} {r['fills_outside_block']:>4} "
              f"{r['notional']:>11,.0f} {r['fees']:>8,.0f} {r['trading_pnl']:>+9,.0f}")
    for s, x in by_seat.items():
        print(f"{s:9} {'all':10} {x['fills']:>5} {x['fills_outside_block']:>4} {x['notional']:>11,.0f} "
              f"{x['fees']:>8,.0f} {x['trading_pnl']:>+9,.0f}")
    print("total", total)


if __name__ == "__main__":
    main()
