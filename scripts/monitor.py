#!/usr/bin/env python
"""
scripts/monitor.py — the seats' health, from their journals (team.journal).

    python scripts/monitor.py logs/*.jsonl                  # live table, every 2 s
    python scripts/monitor.py logs/*.jsonl --once           # print it once
    python scripts/monitor.py logs/*.jsonl --at 15:46:52    # what was each seat doing then
    python scripts/monitor.py logs/*.jsonl --png view.png   # a picture of the session

Live, the table shows each seat and venue:
  * how old its last line is (a seat that stops writing has stopped running);
  * net worth and P&L since the open;
  * orders, fills, cancels and rejects, in total and in the last minute;
  * its quota rejections;
  * whether it is halted, killed or stopped;
  * flashes acted on and link orders sent;
  * the time on_tick takes;
  * its last decision.
--at prints every journal line within --window seconds of a time: the order,
its reason, the signal values behind it and the risk state, so the question
"what was the bot thinking at 14:32?" is answered from the files alone.
"""

from __future__ import annotations

import argparse
import glob
import pathlib
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from team.journal import read  # noqa: E402

DECISIONS = ("order", "cancel", "fill", "reject", "quote")


SHIFT = timedelta(0)        # --align: replayed journals onto the session's clock


def when(rec: dict) -> datetime:
    return datetime.fromisoformat(rec["ts"]) + SHIFT


def align(recs: list[dict], spec: str) -> None:
    """--align EVENT=HH:MM:SS: shift every time so the first EVENT lands there
    (a replay's journals carry the replay's clock, not the session's)."""
    global SHIFT
    event, _, hhmmss = spec.partition("=")
    first = next(r for r in recs if r["kind"] == "event" and r.get("event") == event)
    t = datetime.fromisoformat(first["ts"])
    h, m, sec = map(int, hhmmss.split(":"))
    SHIFT = t.replace(hour=h, minute=m, second=sec, microsecond=0) - t


def load(paths: list[str]) -> list[dict]:
    recs = []
    for p in paths:
        for path in glob.glob(p):
            recs.extend(read(pathlib.Path(path)))
    return sorted((r for r in recs if "ts" in r), key=when)


def health(recs: list[dict], now: datetime | None = None) -> list[dict]:
    """One row per (seat, venue)."""
    now = now or (when(recs[-1]) if recs else datetime.now().astimezone())
    rows: dict[tuple, dict] = {}
    for r in recs:
        if r["kind"] == "start":
            continue
        key = (r.get("seat"), r.get("venue") or "-")
        row = rows.setdefault(key, defaultdict(int, seat=key[0], venue=key[1]))
        row["last"] = when(r)
        kind = r["kind"]
        if kind in DECISIONS:
            row[kind] += 1
            if now - when(r) <= timedelta(minutes=1):
                row[kind + "_1m"] += 1
        if kind in ("order", "quote"):
            row["last_decision"] = (f"{when(r):%H:%M:%S} {r.get('side', 'quote')} "
                                    f"{r.get('qty', '')} {r.get('symbol', '')} "
                                    f"{(r.get('reason') or '')[:48]}")
        if kind == "state":
            row["state"] = r
    out = []
    for row in rows.values():
        st = row.get("state", {})
        risk = st.get("risk") or {}
        msgs = st.get("messages") or {}
        sent = (msgs.get("orders") or 0) + (msgs.get("cancels") or 0)
        flags = [name for name in ("halted", "kill", "stopped") if risk.get(name)]
        out.append({
            "seat": row["seat"].replace("midway_traders_", ""), "venue": row["venue"],
            "age_s": (now - row["last"]).total_seconds(),
            "net_worth": st.get("net_worth", st.get("equity")), "pnl": st.get("pnl"),
            "orders": row["order"] + row["quote"], "orders_1m": row["order_1m"] + row["quote_1m"],
            "fills": row["fill"], "cancels": row["cancel"], "rejects": row["reject"],
            "quota": (msgs.get("rate_limited") or 0) / sent if sent else 0.0,
            "flags": ",".join(flags) or "ok",
            "flashes": "{acted}/{seen}".format(**(st.get("flashes") or {"acted": 0, "seen": 0})),
            "links": (st.get("links") or {}).get("orders", 0),
            "tells": "{}/{}".format((st.get("finale") or {}).get("tells traded", 0),
                                    (st.get("finale") or {}).get("tells", 0)),
            "news": "{}/{}".format((st.get("finale") or {}).get("news traded", 0),
                                   (st.get("finale") or {}).get("news", 0)),
            "tick_us": (st.get("tick_us") or {}).get("mean"),
            "last": row.get("last_decision", ""),
        })
    return sorted(out, key=lambda x: (x["seat"], x["venue"]))


def fmt(v, spec="", none="-"):
    return none if v is None else format(v, spec)


def table(rows: list[dict]):
    from rich.table import Table
    t = Table(title=f"Midway Traders, seat health ({datetime.now():%H:%M:%S})",
              header_style="bold")
    for col in ("seat", "venue", "last line", "net worth", "P&L", "orders (1m)", "fills",
                "cancels", "rejects", "quota", "state", "flashes", "links", "tells",
                "headlines", "tick µs", "last decision"):
        t.add_column(col, overflow="fold")
    for r in rows:
        stale = r["age_s"] > 30
        t.add_row(r["seat"], r["venue"],
                  f"[red]{r['age_s']:.0f}s ago[/red]" if stale else f"{r['age_s']:.0f}s ago",
                  fmt(r["net_worth"], ",.0f"), fmt(r["pnl"], "+,.0f"),
                  f"{r['orders']} ({r['orders_1m']})", str(r["fills"]), str(r["cancels"]),
                  str(r["rejects"]), f"{r['quota']:.1%}",
                  r["flags"] if r["flags"] == "ok" else f"[red]{r['flags']}[/red]",
                  r["flashes"], str(r["links"]), r["tells"], r["news"],
                  fmt(r["tick_us"], ".0f"), r["last"])
    return t


def at(recs: list[dict], hhmmss: str, window: float) -> None:
    """Every line within `window` seconds of a time of day."""
    if not recs:
        return
    day = when(recs[0])
    target = day.replace(**dict(zip(("hour", "minute", "second"),
                                    map(int, hhmmss.split(":")))), microsecond=0)
    for r in recs:
        if abs((when(r) - target).total_seconds()) <= window and r["kind"] != "start":
            extra = {k: v for k, v in r.items() if k not in ("ts", "seat", "venue", "kind")}
            print(f"{when(r):%H:%M:%S.%f}"[:-3], r["seat"].replace("midway_traders_", ""),
                  r.get("venue") or "-", r["kind"].upper(), extra)


CATEGORIES = [("strategy", "#2a78d6"), ("link", "#1baf7a"), ("flash", "#eb6834"),
              ("event", "#6250d6"), ("risk exit", "#e34948"), ("other", "#999999")]


def category(rec: dict) -> str:
    purpose = (rec.get("purpose") or ("quote" if rec["kind"] == "quote" else "")).lower()
    if purpose in ("quote", "model") or purpose.startswith(("trend", "take profit", "held")):
        return "strategy"
    if purpose.startswith(("link", "echo")):
        return "link"
    if purpose.startswith("flash"):
        return "flash"
    if purpose.startswith(("ride", "fade", "reaction")):
        return "event"
    if "stop" in purpose or purpose.startswith("kill"):
        return "risk exit"
    return "other"


def picture(recs: list[dict], out: str) -> None:
    """Per seat: decisions a minute by what made them, the events, and P&L
    where it moves; then the health table."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    def when(rec: dict) -> datetime:            # plot in local wall-clock time
        return globals()["when"](rec).replace(tzinfo=None)

    seats = sorted({r["seat"] for r in recs})
    fig, axes = plt.subplots(len(seats) + 1, 1, figsize=(12, 2.7 * len(seats) + 2.4),
                             gridspec_kw={"height_ratios": [3] * len(seats) + [1.6]})
    t0 = min(when(r) for r in recs)
    for ax, seat in zip(axes, seats):
        mine = [r for r in recs if r["seat"] == seat]
        decisions = [r for r in mine if r["kind"] in ("order", "quote")]
        minutes = sorted({when(r).replace(second=0, microsecond=0) for r in decisions})
        bottom = {m: 0 for m in minutes}
        for name, colour in CATEGORIES:
            counts = {m: 0 for m in minutes}
            for r in decisions:
                if category(r) == name:
                    counts[when(r).replace(second=0, microsecond=0)] += 1
            if any(counts.values()):
                ax.bar(minutes, [counts[m] for m in minutes], width=1 / 1440 * 0.9,
                       bottom=[bottom[m] for m in minutes], color=colour, label=name,
                       align="edge")
                for m in minutes:
                    bottom[m] += counts[m]
        for e in mine:
            if e["kind"] == "event" and e.get("event") in ("FLASH", "TRADING_HALT",
                                                           "CALENDAR_EVENT", "IPO_OPEN",
                                                           "IPO_LISTED"):
                ax.axvline(when(e), color="#555", lw=0.6, ls=":")
                label = e["event"].replace("CALENDAR_EVENT", "EVENT").replace("TRADING_", "")
                sym = (e.get("data") or {}).get("symbol") or ""
                ax.text(when(e), ax.get_ylim()[1] * 0.98, f"{label} {sym}", rotation=90,
                        fontsize=6.5, va="top", ha="right", color="#444")
        states = [r for r in mine if r["kind"] == "state" and r.get("pnl") is not None]
        if states and len({round(r["pnl"], 2) for r in states}) > 1:
            ax2 = ax.twinx()
            ax2.plot([when(r) for r in states], [r["pnl"] for r in states], color="#222",
                     lw=1.2, label="P&L since the open")
            ax2.set_ylabel("P&L ($)", fontsize=8)
            ax2.tick_params(labelsize=7)
            ax2.legend(loc="lower right", fontsize=7, frameon=False)
        fills = sum(r["kind"] == "fill" for r in mine)
        rejects = sum(r["kind"] == "reject" for r in mine)
        ax.set_title(f"{seat.replace('midway_traders_', '')}: {len(decisions)} decisions, "
                     f"{fills} fills, {rejects} rejects", loc="left", fontsize=9)
        ax.set_ylabel("decisions / min", fontsize=8)
        ax.tick_params(labelsize=7)
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
        ax.grid(alpha=0.25, axis="y")
        ax.legend(loc="upper left", fontsize=7, frameon=False, ncol=6)
        ax.set_xlim(t0, max(when(r) for r in recs))
    rows = health(recs)
    cols = ["seat", "venue", "net_worth", "pnl", "orders", "fills", "cancels", "rejects",
            "quota", "flags", "flashes", "links", "tick_us"]
    cell = [[f"{r[c]:.1%}" if c == "quota" else
             (fmt(r[c], ",.0f") if isinstance(r[c], float) else str(r[c])) for c in cols]
            for r in rows]
    axes[-1].axis("off")
    tbl = axes[-1].table(cellText=cell, colLabels=cols, loc="center", cellLoc="center")
    tbl.auto_set_font_size(False)
    tbl.set_fontsize(7.5)
    tbl.scale(1, 1.3)
    axes[-1].set_title("health at the last journal line", loc="left", fontsize=9)
    fig.tight_layout()
    fig.savefig(out, dpi=140)
    plt.close(fig)
    print(f"wrote {out}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("journals", nargs="+", help="logs/*.jsonl (globs are fine)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--at", metavar="HH:MM:SS")
    ap.add_argument("--window", type=float, default=15.0)
    ap.add_argument("--png", metavar="FILE")
    ap.add_argument("--align", metavar="EVENT=HH:MM:SS",
                    help="for a replay: put the first EVENT at this time of day")
    args = ap.parse_args()
    if args.align:
        align(load(args.journals), args.align)
    if args.at:
        at(load(args.journals), args.at, args.window)
        return 0
    if args.png:
        picture(load(args.journals), args.png)
        return 0
    from rich.console import Console
    from rich.live import Live
    if args.once:
        Console(width=220).print(table(health(load(args.journals))))
        return 0
    with Live(table(health(load(args.journals))), refresh_per_second=1) as live:
        while True:
            time.sleep(2.0)
            live.update(table(health(load(args.journals),
                                     datetime.now().astimezone())))


if __name__ == "__main__":
    sys.exit(main())
