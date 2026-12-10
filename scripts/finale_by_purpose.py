"""The finale block's trading P&L by order purpose.

    python scripts/finale_by_purpose.py <repo> <out.json>

The same calculation as finale_trading_pnl.py (finale_window.block_trading),
split by the purpose each order was sent with, so the purposes add up to
the seat's total. "(none)" is fills whose order carried no purpose.
"""
import json
import pathlib
import re
import sys

import finale_window as fw


def group(purpose: str | None) -> str:
    p = re.sub(r"\s*\d+/\d+.*", "", (purpose or "").lower())     # "starter 1/3" -> "starter"
    return p.split(":")[0].split(",")[0].strip() or "(none)"


def main() -> None:
    repo, out = pathlib.Path(sys.argv[1]).resolve(), pathlib.Path(sys.argv[2])
    fees = fw.venue_fees(repo)
    report = {"block": [fw.START.isoformat(), fw.END.isoformat()]}
    for path in fw.journals(repo):
        seat = fw.seat_of(path)
        rows = fw.block_trading(path, fees, key=lambda r: group(r.get("purpose")))
        report[seat] = dict(sorted(rows.items(), key=lambda kv: kv[1]["trading_pnl"]))
        print(seat, "total", round(sum(x["trading_pnl"] for x in rows.values()), 2))
        for g, x in report[seat].items():
            print(f"   {g:30} fills {x['fills']:>5}  notional {x['notional']:>12,.0f}  "
                  f"fees {x['fees']:>+8,.0f}  P&L {x['trading_pnl']:>+9,.0f}")
    out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
