"""
Midway Traders — the features for the HW 8 signal model.

One feature set, computed two ways:

* `session_features(df)` builds them for a whole recorded session at once
  (pandas, offline, for training). One row per tick per symbol, as in the
  week-8 history.
* `SymbolFeatures` builds the same numbers one tick at a time, O(1) per tick,
  for the live trader (team.ml_trader). Nothing in it rescans history.

tests/test_ml_trader.py checks that the two agree on the same ticks; the
model is only valid if the live bot feeds it exactly what it was trained on.

Every feature at tick t uses the mark and book of ticks <= t and nothing
later. The decision is taken at the end of tick t and the order reaches the
venue at t + 1 (one tick of latency, as in the Week 4 backtester), so the
label starts at t + 1: features are strictly before the label window.

Windows were fixed before any model was fitted (HW8_REPORT.md lists every
setting tried).
"""

from __future__ import annotations

import math
from collections import deque

import numpy as np

from team.rolling import RollingWindow

FEATURES = [
    "ret_1", "ret_10", "ret_60", "sma_gap", "ema_gap", "rsi", "macd_hist_bp",
    "boll_z", "rvol_bp", "spread_bp", "imbalance", "micro_gap_bp", "ref_gap_bp",
    "vol_10", "tod", "link",
]

SMA_N = 20            # SMA, Bollinger window
EMA_SPAN = 20
RSI_N = 14            # Wilder smoothing, alpha = 1/14
MACD_FAST, MACD_SLOW, MACD_SIGNAL = 12, 26, 9
RVOL_N = 20           # 1-tick returns in the realized-vol window
VOL_N = 10            # ticks of traded volume
LONG_RET = 60         # longest return lookback (and the momentum baseline)
SESSION_TICKS = 2400  # a week-8 session: 40 minutes at one tick a second
FLAT_EPS = 1e-12      # a standard deviation this small is a flat window

# The three week-8 links (team/README.md, scripts/find_links.py): the
# follower moves `sign` x the leader's move `lag` ticks later. The feature is
# the leader's return over the last `lag` ticks, signed, so that one
# coefficient serves all three followers. 0 for every other symbol.
LINKS = {"GOOGL": ("AMD", 6, 1.0), "AMZN": ("NFLX", 8, -1.0), "TSLA": ("MSFT", 4, -1.0)}

EQUITIES = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "META", "NFLX", "AMD", "INTC"]


def _alpha(span: float) -> float:
    return 2.0 / (span + 1.0)


def book_numbers(bid: float, bid_qty: float, ask: float, ask_qty: float):
    """(mid, spread_bp, imbalance, microprice) from the touch, or None if one-sided."""
    if not (bid and ask and bid > 0 and ask > 0 and bid_qty and ask_qty
            and bid_qty > 0 and ask_qty > 0):
        return None
    mid = (bid + ask) / 2.0
    depth = bid_qty + ask_qty
    micro = (bid * ask_qty + ask * bid_qty) / depth
    return mid, (ask - bid) / mid * 1e4, (bid_qty - ask_qty) / depth, micro


class SymbolFeatures:
    """The feature vector of one symbol, updated once per tick in O(1)."""

    def __init__(self) -> None:
        self.n = 0                                   # ticks seen
        self.marks: deque[float] = deque(maxlen=LONG_RET + 1)
        self.sma = RollingWindow(SMA_N)
        self.rets = RollingWindow(RVOL_N)
        self.vols: deque[float] = deque(maxlen=VOL_N)
        self.vol_sum = 0.0
        self.ema = self.ema_fast = self.ema_slow = self.macd_signal = None
        self.avg_gain = self.avg_loss = None
        # last two-sided book, carried forward while the book is one-sided
        self.book: tuple[float, float, float, float] | None = None

    def update(self, mark: float, bid: float, bid_qty: float, ask: float,
               ask_qty: float, volume: float) -> None:
        """Feed tick t: the mark, the touch and the volume traded in the tick."""
        prev = self.marks[-1] if self.marks else None
        self.marks.append(mark)
        self.n += 1
        self.sma.push(mark)
        if prev is not None:
            self.rets.push(math.log(mark / prev))
            change = mark - prev
            gain, loss = max(change, 0.0), max(-change, 0.0)
            if self.avg_gain is None:
                self.avg_gain, self.avg_loss = gain, loss
            else:
                a = 1.0 / RSI_N
                self.avg_gain += a * (gain - self.avg_gain)
                self.avg_loss += a * (loss - self.avg_loss)
        if self.ema is None:
            self.ema = self.ema_fast = self.ema_slow = mark
            self.macd_signal = 0.0
        else:
            self.ema += _alpha(EMA_SPAN) * (mark - self.ema)
            self.ema_fast += _alpha(MACD_FAST) * (mark - self.ema_fast)
            self.ema_slow += _alpha(MACD_SLOW) * (mark - self.ema_slow)
            macd = self.ema_fast - self.ema_slow
            self.macd_signal += _alpha(MACD_SIGNAL) * (macd - self.macd_signal)
        if len(self.vols) == VOL_N:
            self.vol_sum -= self.vols[0]
        volume = volume or 0.0
        self.vols.append(volume)
        self.vol_sum += volume
        numbers = book_numbers(bid, bid_qty, ask, ask_qty)
        if numbers is not None:
            self.book = numbers

    @property
    def ready(self) -> bool:
        """Every window full (the longest is the 60-tick return)."""
        return len(self.marks) == LONG_RET + 1 and self.sma.full and self.rets.full

    def ret(self, lag: int) -> float:
        """log(mark_t / mark_(t - lag)), lag <= LONG_RET."""
        return math.log(self.marks[-1] / self.marks[-1 - lag])

    def vector(self, tick: int, link: float = 0.0) -> list[float] | None:
        """The FEATURES values at the current tick, or None while warming up."""
        if not self.ready or self.book is None:
            return None
        mark = self.marks[-1]
        mean, std = self.sma.mean, self.sma.pstdev
        boll = (mark - mean) / std if std > FLAT_EPS * mark else 0.0
        rvol = self.rets.pstdev
        rvol = rvol if rvol > FLAT_EPS else 0.0
        if self.avg_loss == 0.0:
            rsi = 100.0 if self.avg_gain > 0.0 else 50.0
        else:
            rsi = 100.0 - 100.0 / (1.0 + self.avg_gain / self.avg_loss)
        macd = self.ema_fast - self.ema_slow
        mid, spread_bp, imbalance, micro = self.book
        return [
            self.ret(1), self.ret(10), self.ret(LONG_RET),
            mark / mean - 1.0,
            mark / self.ema - 1.0,
            rsi,
            (macd - self.macd_signal) / mark * 1e4,
            boll,
            rvol * 1e4,
            spread_bp,
            imbalance,
            (micro - mid) / mid * 1e4,
            (mark - mid) / mid * 1e4,
            math.log1p(self.vol_sum),
            tick / SESSION_TICKS,
            link,
        ]


def link_value(symbol: str, states: dict[str, SymbolFeatures]) -> float:
    """The signed leader return for a follower, 0 for any other symbol."""
    spec = LINKS.get(symbol)
    if spec is None:
        return 0.0
    leader, lag, sign = spec
    st = states.get(leader)
    if st is None or len(st.marks) <= lag:
        return 0.0
    return sign * st.ret(lag)


# ── offline: the same features for a whole session ──────────────────────────

def session_features(df):
    """FEATURES for one session (pandas DataFrame: tick, symbol, mark, bid1,
    bid_qty1, ask1, ask_qty1, volume), one row per tick per symbol.

    Returns the frame with the FEATURES columns added. Every column is a
    backward-looking transform (rolling windows over past rows, EWMs with
    adjust=False, carry-forward of the last two-sided book); a row's features
    never read a later row. NaN where a window is not full yet.
    """
    import pandas as pd

    out = []
    marks_by_symbol = {}
    for symbol, g in df.sort_values(["symbol", "tick"]).groupby("symbol", sort=False):
        g = g.sort_values("tick").copy()
        m = g["mark"].astype(float)
        marks_by_symbol[symbol] = m.set_axis(g["tick"].to_numpy())
        logm = np.log(m)
        g["ret_1"] = logm.diff(1)
        g["ret_10"] = logm.diff(10)
        g["ret_60"] = logm.diff(LONG_RET)
        sma = m.rolling(SMA_N).mean()
        std = m.rolling(SMA_N).std(ddof=0)
        g["sma_gap"] = m / sma - 1.0
        g["ema_gap"] = m / m.ewm(span=EMA_SPAN, adjust=False).mean() - 1.0
        change = m.diff()
        avg_gain = change.clip(lower=0).ewm(alpha=1.0 / RSI_N, adjust=False).mean()
        avg_loss = (-change).clip(lower=0).ewm(alpha=1.0 / RSI_N, adjust=False).mean()
        rsi = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
        rsi = rsi.where(avg_loss != 0.0, np.where(avg_gain > 0.0, 100.0, 50.0))
        g["rsi"] = rsi
        macd = (m.ewm(span=MACD_FAST, adjust=False).mean()
                - m.ewm(span=MACD_SLOW, adjust=False).mean())
        signal = macd.ewm(span=MACD_SIGNAL, adjust=False).mean()
        g["macd_hist_bp"] = (macd - signal) / m * 1e4
        g["boll_z"] = ((m - sma) / std).where(std > FLAT_EPS * m, 0.0)
        rvol = g["ret_1"].rolling(RVOL_N).std(ddof=0)
        g["rvol_bp"] = rvol.where(rvol > FLAT_EPS, 0.0) * 1e4
        bid, ask = g["bid1"].astype(float), g["ask1"].astype(float)
        bq, aq = g["bid_qty1"].astype(float), g["ask_qty1"].astype(float)
        two_sided = (bid > 0) & (ask > 0) & (bq > 0) & (aq > 0)
        mid = ((bid + ask) / 2).where(two_sided)
        depth = (bq + aq).where(two_sided)
        micro = ((bid * aq + ask * bq) / depth)
        # carry the last two-sided book forward (backward-looking ffill only)
        mid_f, micro_f = mid.ffill(), micro.ffill()
        g["spread_bp"] = ((ask - bid) / mid * 1e4).ffill()
        g["imbalance"] = ((bq - aq) / depth).ffill()
        g["micro_gap_bp"] = (micro_f - mid_f) / mid_f * 1e4
        g["ref_gap_bp"] = (m - mid_f) / mid_f * 1e4
        g["vol_10"] = np.log1p(g["volume"].fillna(0.0).astype(float).rolling(VOL_N).sum())
        g["tod"] = g["tick"] / SESSION_TICKS
        out.append(g)
    full = pd.concat(out, ignore_index=True)
    full["link"] = 0.0
    for follower, (leader, lag, sign) in LINKS.items():
        if leader not in marks_by_symbol or follower not in marks_by_symbol:
            continue
        lm = np.log(marks_by_symbol[leader])
        lead_ret = (lm - lm.shift(lag)) * sign            # leader's last `lag` ticks
        rows = full["symbol"] == follower
        full.loc[rows, "link"] = full.loc[rows, "tick"].map(lead_ret).fillna(0.0).to_numpy()
    return full
