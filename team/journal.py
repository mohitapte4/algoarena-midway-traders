"""
Midway Traders — the session journal: one JSON object per line.

The text log (logs/<seat>_<timestamp>.log) is written for people. The journal
(logs/<seat>_<timestamp>.jsonl, same stem) is written for programs: one line
per decision, with the numbers behind it, so a session can be rebuilt and
queried after the fact ("what was the bot thinking at 14:32?"):

    order    what was sent, where, why, the signal values and the risk state
    fill     what traded, the position and average entry afterwards, P&L
    cancel   which order was pulled and why
    reject   the venue's code and message
    quote    (broker) both sides of a requote: prices, sizes, width, skew
    event    session events (halts, earnings, flashes, the IPO book)
    state    every STATE_EVERY_SEC: net worth, P&L since the open, positions,
             open orders, risk flags, message counts, hot-path timing

Every line has `ts` (local time, ISO 8601 with milliseconds and offset),
`seat`, `venue` and `kind`. scripts/monitor.py reads these files, live or
after the session.

The journal is off unless a seat is started for real (BaseTrader.run, the
broker's __main__): tests and backtests write nothing.
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any, IO

SCHEMA_VERSION = 1
STATE_EVERY_SEC = 10.0


def _plain(value: Any) -> Any:
    """JSON-safe: floats rounded to 6 significant places, NaN/inf as null."""
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return float(f"{value:.6g}")
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


class Journal:
    """Appends one JSON line per record; a no-op when it has no file."""

    def __init__(self, path: Path | None = None, seat: str = "") -> None:
        self.path = path
        self.seat = seat
        self._file: IO[str] | None = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._file = open(path, "a", encoding="utf-8", buffering=1)  # line-buffered
            self.write("start", venue=None, schema=SCHEMA_VERSION)

    @property
    def enabled(self) -> bool:
        return self._file is not None

    def write(self, kind: str, *, venue: str | None = None, **fields: Any) -> None:
        if self._file is None:
            return
        record = {"ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                  "seat": self.seat, "venue": venue, "kind": kind}
        record.update(_plain(fields))
        self._file.write(json.dumps(record, separators=(",", ":")) + "\n")

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None


NULL_JOURNAL = Journal()


def journal_beside(text_log: Path | None, seat: str) -> Journal:
    """The journal for a seat: next to its text log, or with a fresh stem."""
    if text_log is None:
        logs = Path(__file__).resolve().parent.parent / "logs"
        text_log = logs / f"{seat}_{datetime.now():%Y%m%d_%H%M%S}.log"
    return Journal(text_log.with_suffix(".jsonl"), seat)


def read(path: Path) -> list[dict]:
    """Every record of a journal file, skipping a torn last line."""
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out
