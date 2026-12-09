"""HW 9 integrated run: the finale seat in the course simulator.

    PYTHONPATH=engine:. python scripts/hw9_integrated_run.py

One bot, trader_1 (team.momentum_trader, the seat that traded the Dec 3
finale), runs through team.sim_seat for 2,000 ticks on seed 7 over AAPL,
NVDA and TSLA. No network. Writes:

    artifacts/finale_session.csv          every trade in the session (to_csv)
    artifacts/finale_session_summary.txt  print_summary and the ASCII P&L plot
    artifacts/finale_equity.png           net worth and drawdown, per tick
    artifacts/finale_metrics.json         the numbers in the table
    artifacts/finale_metrics.md           the table

How the numbers are defined
---------------------------
r[t] is the per-tick return of net worth. The Sharpe-like ratio is
mean(r) / pstdev(r) * sqrt(ticks): the session's return over its own
noise, not annualised (a simulator tick has no calendar length).

The season score is exchange.scoring.score_equity on one snapshot every
SEASON_SNAPSHOT_TICKS (60) ticks, which is how the season was scored. It
subtracts the cash interest a live venue pays (1.2e-4 a snapshot); the
simulator pays none, so a seat that never trades scores -1.00 here, not 0.
The table also scores the same curve with that interest put back
(2e-6 a tick on the whole net worth), which is what the trades would have
scored on a live venue.

Fees: the simulator charges a flat fee_rate on each trade, half to each
side, and pays no rebate. Our orders are market orders, so every fill takes
liquidity: the taker cost is our half of the fee on those fills, and the
maker rebate is zero by construction.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import os
import pathlib
import statistics
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
for path in (ROOT, ROOT / "engine"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from exchange.scoring import (_CASH_INTEREST_PER_TICK, _SNAPSHOT_TICKS,  # noqa: E402
                              max_drawdown, returns, score_equity)
from sim.session import SimSession  # noqa: E402
from team.sim_seat import SimSeat  # noqa: E402

BOT = "my_finale_bot"
TICKS, SEED, SYMBOLS = 2000, 7, ["AAPL", "NVDA", "TSLA"]
OUT = ROOT / "artifacts"


def run():
    bot = SimSeat()
    result = SimSession().run(n_ticks=TICKS, seed=SEED, symbols=SYMBOLS,
                              strategies=[(BOT, bot)], verbose=False)
    return result, bot


def equity_curve(result) -> list[float]:
    """Net worth at the start of every tick, then at the close."""
    trader = next(t for t in result.traders if t.team_id == BOT)
    close = result.exchange.portfolios[BOT].net_worth(result.exchange.ref_prices)
    return trader.pnl_curve + [close]


def metrics(result, bot) -> dict:
    eq = equity_curve(result)
    r = returns(eq)
    vol = statistics.pstdev(r)
    snaps = eq[::_SNAPSHOT_TICKS]
    if (len(eq) - 1) % _SNAPSHOT_TICKS:
        snaps.append(eq[-1])
    season = score_equity(snaps)
    accrued = [v * (1 + _CASH_INTEREST_PER_TICK) ** (i * _SNAPSHOT_TICKS)
               for i, v in enumerate(snaps)]
    accrued[-1] = snaps[-1] * (1 + _CASH_INTEREST_PER_TICK) ** (len(eq) - 1)

    ours = [t for t in result.exchange.trade_log if BOT in (t.buyer_id, t.seller_id)]

    def taker(t):
        return (t.buyer_id if t.aggressor == "buy" else t.seller_id) == BOT

    portfolio = result.exchange.portfolios[BOT]
    notional = sum(t.price * t.quantity for t in ours)
    taker_cost = sum(t.fee / 2 for t in ours if taker(t))
    maker_fees = sum(t.fee / 2 for t in ours if not taker(t))
    return {
        "ticks": TICKS, "seed": SEED, "symbols": SYMBOLS,
        "start_net_worth": eq[0],
        "end_net_worth": eq[-1],
        "total_return": eq[-1] / eq[0] - 1,
        "vol_per_tick": vol,
        "sharpe_like": (statistics.fmean(r) / vol * math.sqrt(len(r))) if vol else 0.0,
        "max_drawdown": max_drawdown(eq),
        "season_score": season["risk_adjusted"],
        "season_score_with_cash_interest": score_equity(accrued)["risk_adjusted"],
        "season_snapshots": season["snapshots"],
        "season_vol_per_snapshot": season["vol"],
        "fills": len(ours),
        "taker_fills": sum(1 for t in ours if taker(t)),
        "traded_notional": notional,
        "turnover": notional / eq[0],
        "taker_cost": taker_cost,
        "maker_fees_paid": maker_fees,
        "maker_rebate": 0.0,
        "fees_total": portfolio.total_fees_paid,
        "gross_pnl_before_fees": eq[-1] - eq[0] + portfolio.total_fees_paid,
        "kill_switch_tripped": bot.seat.kill.tripped,
        "open_positions": {k: v for k, v in portfolio.positions.items() if v},
    }


def money(x: float, sign: bool = False) -> str:
    return f"{'-' if x < 0 else '+' if sign else ''}${abs(x):,.2f}"


def table(m: dict) -> str:
    rows = [
        ("Total return", f"{m['total_return']:+.4%}",
         f"{money(m['start_net_worth'])} to {money(m['end_net_worth'])}"),
        ("Volatility of returns", f"{m['vol_per_tick']:.3e} a tick",
         f"{m['season_vol_per_snapshot']:.3e} per 60-tick snapshot"),
        ("Sharpe-like", f"{m['sharpe_like']:+.3f}",
         "mean / pstdev of tick returns x sqrt(ticks), not annualised"),
        ("Max drawdown", f"{m['max_drawdown']:.4%}", "peak to trough, per tick"),
        ("score_equity risk_adjusted", f"{m['season_score']:+.4f}",
         f"{m['season_snapshots']} snapshots, 60 ticks apart; the sim pays no "
         "cash interest, so never trading scores -1.00"),
        ("... with the venue's cash interest", f"{m['season_score_with_cash_interest']:+.4f}",
         "the same curve plus 2e-6 a tick, as a live venue pays; never trading scores -0.02 "
         "(the last snapshot is 20 ticks)"),
        ("Turnover", f"{m['turnover']:.2f}x",
         f"{money(m['traded_notional'])} traded over {m['fills']} fills"),
        ("Fees: taker cost", money(m['taker_cost']),
         f"{m['taker_fills']} of {m['fills']} fills took liquidity (market orders)"),
        ("Fees: maker rebate", money(m['maker_rebate']),
         "the simulator pays no rebate and our orders never rest"),
        ("P&L before fees", money(m['gross_pnl_before_fees'], sign=True),
         f"{money(m['end_net_worth'] - m['start_net_worth'], sign=True)} after "
         f"{money(m['fees_total'])} of fees"),
    ]
    lines = ["| Metric | Value | Note |", "|---|---|---|"]
    lines += [f"| {a} | {b} | {c} |" for a, b, c in rows]
    return "\n".join(lines)


def plot(eq: list[float], path: pathlib.Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    blue, ink, muted, grid = "#257de0", "#191919", "#666666", "#e6e6e6"
    peak, dd = -math.inf, []
    for v in eq:
        peak = max(peak, v)
        dd.append((v / peak - 1) * 100)
    ticks = range(len(eq))

    fig, (top, bottom) = plt.subplots(
        2, 1, figsize=(9, 5.2), sharex=True, gridspec_kw={"height_ratios": [3, 1.3]})
    for ax in (top, bottom):
        ax.spines[["top", "right"]].set_visible(False)
        ax.spines[["left", "bottom"]].set_color(muted)
        ax.tick_params(colors=muted, labelsize=8)
        ax.grid(axis="y", color=grid, linewidth=0.8)
        ax.set_axisbelow(True)

    top.axhline(eq[0], color=muted, linewidth=1, linestyle=(0, (4, 3)))
    top.text(len(eq) * 0.99, eq[0], "start $100,000 ", color=muted, fontsize=8,
             ha="right", va="bottom")
    top.plot(ticks, eq, color=blue, linewidth=2)
    top.annotate(f"${eq[-1]:,.2f}", (len(eq) - 1, eq[-1]), xytext=(4, 0),
                 textcoords="offset points", color=ink, fontsize=8, va="center")
    top.yaxis.set_major_formatter(matplotlib.ticker.StrMethodFormatter("${x:,.0f}"))
    top.set_title(f"trader_1 in the simulator: net worth per tick (seed {SEED}, "
                  f"{', '.join(SYMBOLS)})", color=ink, fontsize=10, loc="left")

    bottom.fill_between(ticks, dd, 0, color=blue, alpha=0.25, linewidth=0)
    bottom.plot(ticks, dd, color=blue, linewidth=1)
    bottom.set_ylabel("drawdown %", color=muted, fontsize=8)
    bottom.set_xlabel("tick", color=muted, fontsize=8)
    bottom.set_xlim(0, len(eq) - 1)

    fig.tight_layout()
    fig.savefig(path, dpi=150, facecolor="#ffffff")
    plt.close(fig)


def main() -> None:
    os.chdir(ROOT)                     # so the trade log prints a relative path
    OUT.mkdir(exist_ok=True)
    result, bot = run()

    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        result.print_summary()
        result.plot_pnl()
        result.to_csv("artifacts/finale_session.csv")
    text = printed.getvalue()
    (OUT / "finale_session_summary.txt").write_text(text, encoding="utf-8")
    print(text)

    m = metrics(result, bot)
    plot(equity_curve(result), OUT / "finale_equity.png")
    (OUT / "finale_metrics.json").write_text(json.dumps(m, indent=2) + "\n", encoding="utf-8")
    md = table(m)
    (OUT / "finale_metrics.md").write_text(md + "\n", encoding="utf-8")
    print(md)
    print(f"\n  artifacts written to {OUT.relative_to(ROOT)}/")


if __name__ == "__main__":
    main()
