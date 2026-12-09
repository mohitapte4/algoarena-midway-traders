"""
Midway Traders — momentum trader (seat: midway_traders_trader_1).

Strategy: a moving-average crossover. When the average of the last 10 mid
prices is more than 0.3% above the average of the last 40, the symbol is
treated as trending up and a bid rests at the touch; when it is more than
0.3% below, shares are offered at the touch: those held and, once the
venue allows shorts, up to MAX_SHORT more. The buffer keeps the bot
out of calm, noisy markets, where a short-horizon trend signal does not
cover its trading costs; it is raised automatically if the venue's fees make
0.3% too thin (BaseTrader.min_edge).

The windows were 5/20 until Week 6. At that speed the signal lost to doing
nothing on the Session 5 tape (BACKTEST.md): the next mid move runs against
it, mostly bid-ask bounce. Replayed at the Nov 6 house fees (40 bp taker, no
rebate), 10/40 was the only setting ahead of doing nothing on both the
Week 5 and Week 3 tapes (+$688, +$207), though within one session's noise.

Scheduled events are traded from the message, not the chart: this seat
rides good news and fades bad news (team.events); with shorts allowed the
fade sells below flat, so bad news is ridden down too. Ahead of an event its
quotes in that name are pulled, so the crossover never trades the ramp.

Profit booking. Until Nov 28 a crossover position had only two exits: the
opposite signal (a reversal of a full buffer, by which time most of the gain
was gone) and the 1.5% stop-loss under the entry. A winner could rise, fall
back and stop out at -1.5%, and the seat added 5 shares every tick the trend
held, up to the 200-share seat cap. Now, for positions the crossover opened
(event rides, IPO allocations and flash trades keep their own exits):
  * take profit at TAKE_PROFIT_X buffers over the entry (maker, at the touch);
  * once up one buffer, a trailing stop TRAIL_X buffers under the best bid
    since entry (taker: it is protecting a gain);
  * when the short average falls back to the long one and the gain still
    covers costs, book it rather than wait for the reverse signal;
  * out after MAX_HOLD_SEC, the horizon the signal was built for;
  * the crossover builds at most MAX_POSITION shares a name, long or short.
Shorts mirror all of it. The levels are multiples of the entry buffer, so
they widen with the fees the same way the entry does.

The starter order, stop-loss, maker quoting and risk limits come from
team.base_trader.

Run (0.1 s loop — reaction speed decides the event race):
    make momentum
    TICK_INTERVAL=0.1 TEAM_ID=midway_traders_trader_1 python -m team.momentum_trader
"""

from __future__ import annotations

import logging
import math
import os

from team import config
from team.base_trader import SAMPLE_SEC, BaseTrader, Signal, configure_logging
from team.events import FADE, RIDE
from team.indicators import EMA
from team.rolling import Sampler

logger = logging.getLogger(__name__)

SHORT_WINDOW = 10
LONG_WINDOW = 40
BUFFER = 0.003            # 0.3% band around the long average
QUANTITY = 5              # shares per quote
TAKE_PROFIT_X = 2.0       # book the gain at twice the entry buffer (0.6% at 0.3%)
TRAIL_X = 1.0             # once up one buffer, give back at most one buffer
MAX_HOLD_SEC = 120.0      # a crossover trade is a short-horizon bet
MAX_POSITION = 4 * QUANTITY   # shares the crossover may build in one name
EMA_SPAN = 120                # samples (SAMPLE_SEC apart, 60 s live): slower than the 40-sample
                              # long average, or it would agree with every crossover call


def crossover(short_ma: float, long_ma: float, buffer: float = BUFFER) -> int:
    """The trend call: +1 when the short average is more than `buffer` above
    the long one, -1 when more than `buffer` below, 0 in between.

    Pure: no I/O, no clock, no state. A missing, zero or NaN average is no
    call, so a bad price can never become an order.
    """
    if not (math.isfinite(short_ma) and math.isfinite(long_ma)) or long_ma <= 0:
        return 0
    if short_ma > long_ma * (1 + buffer):
        return 1
    if short_ma < long_ma * (1 - buffer):
        return -1
    return 0


class MomentumTrader(BaseTrader):
    """Moving-average crossover quoting, plus event rides and fades."""

    EVENT_MODES = frozenset({RIDE, FADE})
    MAX_SHORT = 100           # team limit: −100 here and −150 broker, of 800
    WINDOWS = (SHORT_WINDOW, LONG_WINDOW)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._opened: dict[str, tuple[int, float]] = {}   # symbol -> (side, when)
        self._best: dict[str, float] = {}   # best bid (long) / ask (short) since then
        # USE_EMA_FILTER (default OFF): symbol -> EMA of the sampled mids
        self.ema: dict[str, EMA] = {}
        self._ema_sampler = Sampler(SAMPLE_SEC)

    def _tick(self, market, portfolio) -> Signal | None:
        if config.USE_EMA_FILTER:                 # feature flag, default OFF
            self._update_trend(market)            # sends nothing: the kill switch still decides first
        return super()._tick(market, portfolio)

    def _update_trend(self, market) -> None:
        """One O(1) EMA update per symbol per sample, before any early return
        in the tick (a tick that returns on an event would otherwise starve
        the other names' averages). Fed the crossover's own price stream."""
        now = self._clock()
        for symbol in market.symbols():
            window = self._rolling(market, symbol, SHORT_WINDOW)
            px = window.last if window else None
            if (px and math.isfinite(px) and px > 0
                    and self._ema_sampler.due(symbol, now)):
                self.ema.setdefault(symbol, EMA(span=EMA_SPAN)).update(px)

    def _trend_agrees(self, symbol: str, view: int, market) -> bool:
        """Buy only above the EMA, sell only below it, never before it is warm."""
        ema = self.ema.get(symbol)
        window = self._rolling(market, symbol, SHORT_WINDOW)
        last = window.last if window else None
        if view == 0 or ema is None or not ema.ready or last is None:
            return False
        return last > ema.value if view > 0 else last < ema.value

    def _own_position(self, symbol: str) -> int:
        """Shares this seat bought (+) or sold short (-) and still carries."""
        return self._bought.get(symbol, 0) - self._shorted.get(symbol, 0)

    def _track(self, symbol: str, market, now: float) -> int:
        """Note when a position opened and its best price since; return it."""
        pos = self._own_position(symbol)
        side = (pos > 0) - (pos < 0)
        if side == 0:
            self._opened.pop(symbol, None)
            self._best.pop(symbol, None)
            return 0
        bid, ask = market.best_bid(symbol), market.best_ask(symbol)
        if self._opened.get(symbol, (0, 0.0))[0] != side:
            self._opened[symbol] = (side, now)
            self._best.pop(symbol, None)
        price = bid if side > 0 else ask
        if price:
            best = self._best.get(symbol, price)
            self._best[symbol] = max(best, price) if side > 0 else min(best, price)
        return pos

    def _book_profit(self, symbol: str, pos: int, market, now: float, buffer: float,
                     short_ma: float, long_ma: float) -> Signal | bool | None:
        """An exit for a crossover position: a Signal to send, True if an exit
        is already working (no new entry this tick), None if none is due."""
        long_side = pos > 0
        price = market.best_bid(symbol) if long_side else market.best_ask(symbol)
        best = self._best.get(symbol)
        if not price or not best:
            return None
        if long_side:
            entry = self._cost[symbol] / self._bought[symbol]
            gain, best_gain = price / entry - 1.0, best / entry - 1.0
            gave_back = 1.0 - price / best
            faded = short_ma <= long_ma
        else:
            entry = self._short_cost[symbol] / self._shorted[symbol]
            gain, best_gain = entry / price - 1.0, entry / best - 1.0
            gave_back = price / best - 1.0
            faded = short_ma >= long_ma
        taker = False
        if gain >= TAKE_PROFIT_X * buffer:
            rule = "take_profit"
            why = f"take profit {gain:+.2%} over entry {entry:.2f}"
        elif best_gain >= buffer and gave_back >= TRAIL_X * buffer:
            rule = "trailing_stop"
            why = f"trailing stop: {gave_back:.2%} off the best {best:.2f}, {gain:+.2%} kept"
            taker = True
        elif faded and gain > self.min_edge():
            rule = "trend_gone"
            why = f"trend gone, {gain:+.2%} booked"
        elif now - self._opened[symbol][1] >= MAX_HOLD_SEC:
            rule = "max_hold"
            why = f"held {MAX_HOLD_SEC:.0f}s, {gain:+.2%}"
        else:
            return None
        side = "sell" if long_side else "buy"
        self.explain(symbol, exit=rule, entry=entry, gain=gain, best=best,
                     held_s=now - self._opened[symbol][1], short_ma=short_ma,
                     long_ma=long_ma, position=pos)
        qty = min(pos, self.sellable(symbol)) if long_side else -pos
        if qty < 1:
            return True
        self._withdraw(symbol, "buy" if long_side else "sell", now)
        if taker:
            live = self.orders.live(symbol, side)
            if live is not None:
                if not live.taker:
                    self._cancel(live, now)       # free the shares, then take
                return True
            return self._place(symbol, side, qty, price, now, why, taker=True) or True
        return self._quote(symbol, side, qty, now, why) or True

    def _signal(self, market, portfolio, net_worth: float, now: float,
                halted: bool) -> Signal | None:
        """10/40 moving-average crossover with a fee-aware buffer.

        Both averages are rolling (team.rolling), so a tick costs O(1) per
        symbol however long the history is.
        """
        buffer = max(BUFFER, self.min_edge())
        for symbol in sorted(market.symbols()):
            if self._in_window(symbol, now):
                continue
            stale = self._stale(symbol, market, now)
            long_w = self._rolling(market, symbol, LONG_WINDOW)
            if long_w is None or not long_w.full:
                continue
            short_ma = self._rolling(market, symbol, SHORT_WINDOW).mean
            long_ma = long_w.mean
            if not (math.isfinite(short_ma) and math.isfinite(long_ma) and long_ma > 0):
                continue                          # a bad print in the window: no view
            trend = f"short {short_ma:.2f} / long {long_ma:.2f}"

            pos = self._track(symbol, market, now)
            self.explain(symbol, short_ma=short_ma, long_ma=long_ma,
                         gap=short_ma / long_ma - 1.0, buffer=buffer, position=pos)
            if pos:
                booked = self._book_profit(symbol, pos, market, now, buffer,
                                           short_ma, long_ma)
                if isinstance(booked, Signal):
                    return booked
                if booked:
                    continue                      # an exit is working
            if stale:
                continue                          # a frozen book: exits only

            view = crossover(short_ma, long_ma, buffer)
            if config.USE_EMA_FILTER and not self._trend_agrees(symbol, view, market):
                view = 0                          # v1.1.0 trend filter, default OFF
            if view > 0 and not halted:
                if pos >= MAX_POSITION:
                    continue                      # big enough: no more adding
                signal = self._quote(symbol, "buy", min(QUANTITY, MAX_POSITION - max(pos, 0)),
                                     now, trend, net_worth)
                if signal:
                    return signal
                continue

            self._withdraw(symbol, "buy", now)
            if view < 0:
                qty = min(QUANTITY, self.sellable(symbol, allow_short=pos > -MAX_POSITION))
                if qty >= 1:
                    signal = self._quote(symbol, "sell", qty, now, trend,
                                         allow_short=True)
                    if signal:
                        return signal
        return None


if __name__ == "__main__":
    log_path = configure_logging(os.environ.get("TEAM_ID", "trader"))
    logger.info("Logging to %s", log_path)
    MomentumTrader().run()
