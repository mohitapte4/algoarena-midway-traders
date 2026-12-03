"""
Midway Traders — shared plumbing for the strategy traders.

A strategy subclasses BaseTrader and implements `_signal()`. Everything else
is common to every seat, so each strategy gets the same protections.

Every tick, in order:
  0. Flashes (team.flash, week 7): a FLASH event's entry is sent the moment
     the event arrives (team.venue.TeamBot), and again from the tick if that
     failed; the tick then expires the entry and rests the exit at the
     pre-flash mid. While a flash plays out, steps 3-5 leave the name alone.
  1. Nothing is sent during the pre-open auction, after the reject budget is
     spent, or before the exchange has sent the seat's portfolio (it does so
     after the first fill) — except the starter order and event reactions.
  2. Event plans (team.events): when a CALENDAR_EVENT or SHOCK fires, ride
     good news / fade bad news. These outrank everything else.
     Every event also gets a reaction, because the session checks that each
     seat sends an order or cancel within 60 s of every event: the seat's
     other orders in the name are cancelled and, unless a plan or the
     strategy trades the name first, a 5-share bid rests at the settle level
     once the ramp is over.
  3. Exits: a stop-loss sells shares bought below their average entry, or
     buys back shares sold short above theirs. IPO allocations rest an ask
     at the expected listing pop instead, with a wider stop.
  4. A starter order (5 shares) is placed until one fill is confirmed, so the
     session always has at least one fill. It is re-sent if not filled.
  5. The strategy's `_signal()`, with every buy checked against team.risk
     limits. Symbols with a scheduled event coming up are left alone.

How orders are priced. The seat is a maker by default: strategy entries and
exits rest at the touch (bid for buys, ask for sells) and earn the maker
rebate instead of paying the taker fee. Only the races take liquidity: the
event ride entry and fade sale, the stop-loss and the starter.

Every order passes one gate (`_place`), built so the venue never has reason
to refuse it — the seat must stay under 10 rejected orders a session:
  * sells never exceed the shares held minus the shares already offered,
    plus MAX_SHORT once the venue allows shorts (0 for a long-only seat);
  * buys stay inside this seat's share cap and its cash, fee included;
  * at most one order per symbol and side; an order that would cross the
    seat's own resting order waits for that order to be cancelled first
    (self-trade prevention cancels it and counts a reject);
  * prices stay inside the venue's LULD band;
  * orders and cancels are paced well inside the team's message quota
    (ORDERS_PER_SEC, ORDER_BURST).
Rejects that still happen pause the symbol, and at REJECT_BUDGET the seat
stops sending orders for the rest of the session. A RATE_LIMITED answer is
not counted toward that budget: it pauses the seat for a tick, and a refused
cancel is sent again.

The hot path is O(1) per message: the strategies read rolling windows fed by
each book update (on_book, team.rolling), and the time on_tick and message
handling take is logged once a minute with the message count, the quota
rejections and the cancellation-fee bill (team.hotpath).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from arena import Signal, Trader      # first: puts the engine on sys.path
import trader.config as _trader_config  # noqa: E402  (engine module)
from shared.exchange_url import exchange_urls  # noqa: E402  (engine module)
from team.events import (
    DEFAULT_OVERSHOOT, DEFAULT_RAMP_TICKS, EXCHANGE_TICK_SEC, FADE, RIDE,
    EventPlan, designed_edge, size_fraction,
)
from team.flash import (
    FLASH_SHARES, QUIET_SEC, FlashLog, FlashPlan, entry_order, exit_price, parse_flash,
    start_price,
)
from team.hotpath import REPORT_EVERY_SEC, LatencyMeter, MessageMeter
from team.journal import NULL_JOURNAL, STATE_EVERY_SEC, journal_beside
from team.leadlag import TICK_SEC as LINK_TICK_SEC, EchoPlan, LinkTracker, echo_plans
from team.risk import HARD_GROSS, EventLimits, KillSwitch, RiskLimits, TradingState
from team.routing import Router, VenueQuote
from team.rolling import RollingWindow, Sampler
from team.venue import CANCEL_RACE, NOT_ORDER_ERRORS, Order, OwnOrders, TokenBucket

logger = logging.getLogger(__name__)

# The engine logs order acknowledgements at DEBUG; enable that level for its
# trader logger only so each order_ack appears in the session log.
logging.getLogger("trader.trader").setLevel(logging.DEBUG)

STARTER_QUANTITY = 5
STARTER_RETRY_SEC = 30.0  # re-send the starter if it has not filled by then
STARTER_MAX_ATTEMPTS = 3

DEFAULT_TAKER = 0.004     # house venue from Nov 6, until FEE_SCHEDULE says otherwise
DEFAULT_REBATE = 0.0
EDGE_MARGIN = 1.25        # a signal must clear its cost by this factor

SEAT_MAX_SHARES = 200     # per symbol: held + on order. The team limit (800
                          # from week 4) counts both seats' orders and the
                          # broker's inventory and bids (team.broker
                          # MAX_INVENTORY = 150), so 2 × 200 + 150 stays under.
PRICE_BAND = 0.09         # venue rejects limits beyond ±10% of the mark by
                          # default; a week's LULD_BAND_PCT can tighten it
ORDERS_PER_SEC = 1.5      # orders + cancels. Week 7 meters 8 messages per
ORDER_BURST = 3.0         # 1 s tick for the whole team on a venue (burst 24):
                          # broker 4.5 + two seats at 1.5 = 7.5 a second
QUOTE_DRIFT = 0.001       # re-quote once the touch is 10 bp away
TICK_SIZE = 0.01

REJECT_BUDGET = 8         # stop sending at this many rejects (limit is 10)
REJECT_COOLDOWN_SEC = 10.0
RATE_LIMIT_PAUSE_SEC = 1.0
SAMPLE_SEC = 0.5          # one mid per 0.5 s into the windows (team.rolling.Sampler)
LEDGER_SETTLE_SEC = 1.0   # trust the venue's positions this long after a fill
WINDOW_MARGIN_SEC = 10.0  # event window extends this far past the deadline
REACTION_EXPIRY_SEC = 45.0  # inside the session check's 60-tick window
SSR_GUARD = 0.05          # no new shorts this far below the open: the venue's
                          # short-sale rule (6%) refuses shorts that hit bids

# The bookbuild. The venue sets a listing's hidden value at offer ×
# exp(N(12%, 18%)) (exchange/ipo.py): +15% expected, below the offer about a
# quarter of the time. An undersubscribed book prices at the bottom of the
# range whatever the bid, so the seat bids the top of the range; two seats
# at 200 keep the team at 400 of its 800-share limit, leaving the broker room.
ECHO_SHARES = 60          # the earnings echo trade (team.leadlag.EchoPlan): one
                          # event order's worth, about $15k of AMZN
ECHO_CROSS = 0.002        # the echo exit crosses the touch by this much: the
                          # drift is gone in a few ticks, so it must fill
LINK_SHARES = 2           # per link order: the echo is smaller than the spread
                          # (team.leadlag), so this is a small maker order
IPO_SHARES = 200
IPO_CASH_MARGIN = 1.1     # pass unless cash covers the indication with room
IPO_TAKE_PROFIT = 1.12    # rest the allocation at the median pop, exp(12%)
IPO_STOP = 0.08           # listing-day swings run ~3% a tick: a wider stop


@dataclass(frozen=True)
class Reaction:
    """The order one fired event is owed if nothing else trades the name."""

    symbol: str
    t0: float                 # when the event arrived (bot clock)
    start: float              # bid once the ramp is over
    settle: float             # pre × (1 + pct): the bid pays no more
    expires: float


class BaseTrader(Trader):
    """Maker quotes, event plans, starter order, stop-loss and risk limits."""

    # Which event legs this seat trades (team.events.RIDE / FADE).
    EVENT_MODES: frozenset[str] = frozenset()
    # Shares per symbol this seat may sell short once the venue allows it.
    MAX_SHORT: int = 0
    # Rolling windows (in book updates) the strategy reads, kept per symbol.
    WINDOWS: tuple[int, ...] = ()

    def __init__(self, limits: RiskLimits | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 event_limits: EventLimits | None = None) -> None:
        super().__init__()
        self.limits = limits or RiskLimits()
        self.event_limits = event_limits or EventLimits()
        self._clock = clock
        self.trading_state = TradingState(lambda: self._clock())
        # Phase 3: one switch that stops every new order (team.risk.KillSwitch)
        self.kill = KillSwitch(getattr(_trader_config, "TEAM_ID", "trader"),
                               lambda: self._clock())
        self._preopen = False
        self._start_net_worth: float | None = None
        self._halt_logged = False
        self._starter_filled = False
        self._starter_attempts = 0
        self._starter_sent_at: float | None = None
        # shares this bot bought and still holds, and what they cost
        self._bought: dict[str, int] = {}
        self._cost: dict[str, float] = {}
        # shares this bot sold short and has not bought back, and the proceeds
        self._shorted: dict[str, int] = {}
        self._short_cost: dict[str, float] = {}
        self._shorts_allowed = False          # from SESSION_OPEN's flags
        self._no_short: set[str] = set()      # refused a short: SSR or borrow
        self._open_mid: dict[str, float] = {}
        # IPO deals priced this session: symbol -> offer price
        self._ipo_offer: dict[str, float] = {}
        self._ipo_unbooked: set[str] = set()
        # listed but not equities (e.g. the index future): never ordered
        self.untradeable: set[str] = set()
        # the venue's mark per symbol: the LULD band is measured from it
        self.marks: dict[str, float] = {}
        self._fills = 0
        self._last_note: dict[str, str] = {}

        # orders on the book and the venue's view of them
        self.orders = OwnOrders()
        self._bucket = TokenBucket(ORDERS_PER_SEC, ORDER_BURST)
        self._cancels: list[Order] = []
        self.rejects: Counter[str] = Counter()
        self._stopped = False
        self._paused_until = 0.0
        self._cooldown: dict[str, float] = {}
        # positions from our own fills, to cover the lag before the venue's
        # portfolio update arrives
        self._ledger: dict[str, int] = {}
        self._seen_positions: dict[str, int] | None = None
        self._last_fill_at = -math.inf

        # fees, from FEE_SCHEDULE
        self.taker = DEFAULT_TAKER
        self.rebate = DEFAULT_REBATE

        # events
        self._last_mid: dict[str, float] = {}
        self._session_tick: int | None = None   # exchange tick at the open
        self._windows: dict[str, tuple[float, float]] = {}   # "*" = all
        self._new_events: list[dict] = []
        self._plans: dict[str, EventPlan] = {}
        self._reactions: dict[str, Reaction] = {}
        self._last_order_at: dict[str, float] = {}
        self._last_ramp = (DEFAULT_RAMP_TICKS, DEFAULT_OVERSHOOT)
        self.finished_plans: list[EventPlan] = []

        # flashes (team.flash)
        self._flashes: dict[str, FlashPlan] = {}
        self._flash_quiet: dict[str, float] = {}
        self.flash_log = FlashLog()
        self._halted = False

        # lead-lag links (team.leadlag): cues, and each resting link order
        # with the time its echo has passed
        self.links = LinkTracker()
        # venues (team.routing): set by run() when the seat has two
        self.venue = "home"
        # Whether this connection's marks feed the lead-lag tracker. One
        # connection does; the others share its tracker and only read it.
        self.link_feed = True
        self.router: Router | None = None
        self._online = False
        self._link_orders: list[tuple[Order, float]] = []
        self._echoes: dict[str, EchoPlan] = {}      # follower -> plan
        self.link_counts: Counter[str] = Counter()

        # rolling statistics fed by every book update (on_book), O(1) each
        self._stats: dict[str, dict[int, RollingWindow]] = {}
        self._sampler = Sampler(SAMPLE_SEC)
        self._book_feed = False

        # the hot path, measured
        self.tick_time = LatencyMeter("on_tick")
        self.tick_gap = LatencyMeter("time between ticks")
        self.message_time = LatencyMeter("message handling")
        self.messages = MessageMeter()
        self._last_tick_t: float | None = None
        self._next_report: float | None = None

        # the session journal (team.journal): off unless run() opens it
        self.journal = NULL_JOURNAL
        self._why: dict[str, dict] = {}     # symbol -> the numbers behind its order
        self._next_state: float | None = None

        # this tick's market and portfolio, so helpers need not pass them
        self._market = None
        self._portfolio = None

    # ── required hook ───────────────────────────────────────────────────

    def on_tick(self, market, portfolio) -> Signal | None:
        """Return at most one Signal per tick, or None. Timed: see hotpath."""
        t = time.perf_counter()
        if self._last_tick_t is not None:
            self.tick_gap.add(t - self._last_tick_t)
        self._last_tick_t = t
        try:
            return self._tick(market, portfolio)
        finally:
            self.tick_time.add(time.perf_counter() - t)
            self._maybe_report()
            self._journal_state()

    def _tick(self, market, portfolio) -> Signal | None:
        self.kill.poll()
        if self.kill.tripped:
            return self._kill_step(market, portfolio)
        if self._preopen or self._stopped:
            return None
        now = self._clock()
        self._market, self._portfolio = market, portfolio
        self.orders.expire(now)
        self._sync_ledger(portfolio, now)
        self._book_ipo(portfolio)

        net_worth = portfolio.net_worth(market)
        if self._start_net_worth is not None:
            self._halted = self.limits.halted(net_worth, self._start_net_worth)
        # A flash pays only the first orders in, so it comes before anything.
        signal = self._flash_step(market, now)
        if signal is not None:
            return signal
        if self._start_net_worth is None:
            # The exchange sends this seat its portfolio only after its first
            # fill; until then the local Portfolio reports a placeholder that
            # is lower than the real net worth. Only the starter and event
            # reactions may trade on it (sized against the placeholder, so the
            # limits are stricter); the first fill brings the real numbers,
            # and the loss limit is anchored to those.
            if not self._has_server_state(portfolio, net_worth):
                self._record_mids(market)
                signal = None
                if not self._starter_filled:
                    signal = self._starter(market, portfolio, net_worth, now, False)
                return signal or self._reaction_signal(market, now, False)
            self._start_net_worth = net_worth
            logger.info("RISK   session reference net worth %.2f", net_worth)
        if self.limits.kill_hit(net_worth, self._start_net_worth):
            self.kill.trip(f"net worth {net_worth:,.2f} is {self.limits.kill_loss:.0%} "
                           f"below the open ({self._start_net_worth:,.2f})")
            return self._kill_step(market, portfolio)
        halted = self.limits.halted(net_worth, self._start_net_worth)
        if halted and not self._halt_logged:
            self._halt_logged = True
            logger.warning("RISK   session loss limit reached (net worth %.2f vs "
                           "%.2f at the open): no new positions, exits only",
                           net_worth, self._start_net_worth)

        self._open_plans(net_worth, halted)
        self._record_mids(market)
        self._pull_quotes_in_windows(now)

        signal = self._event_signal(market, now, halted)
        if signal is None:
            signal = self._reaction_signal(market, now, halted)
        if signal is None:
            signal = self._stop_loss(market, portfolio, now)
        if signal is None:
            signal = self._ipo_exit(market, now)
        if signal is None:
            signal = self._echo_step(market, net_worth, now, halted)
        if signal is None:
            signal = self._link_step(market, net_worth, now, halted)
        if signal is None and not self._starter_filled:
            signal = self._starter(market, portfolio, net_worth, now, halted)
        if signal is None:
            signal = self._signal(market, portfolio, net_worth, now, halted)
        return signal

    # ── optional hooks ──────────────────────────────────────────────────

    def on_fill(self, side: str, symbol: str, quantity: int,
                price: float) -> None:
        """Record an execution against its order, the ledger and any plan."""
        now = self._clock()
        self._fills += 1
        self._starter_filled = True
        self._last_fill_at = now
        before = self._ledger.get(symbol, self._position(symbol))
        self._ledger[symbol] = before + (quantity if side == "buy" else -quantity)
        order = self.orders.on_fill(symbol, side, quantity, price, now)
        plan = self._plans.get(symbol)
        if plan is not None and order is not None and order.purpose.startswith(plan.mode):
            plan.record(side, quantity, price)
        flash = self._flashes.get(symbol)
        if flash is not None and order is not None:
            if order.purpose == "flash entry":
                flash.filled += quantity
            elif order.purpose == "flash exit":
                flash.exited += quantity
        if order is not None and order.purpose == "link":
            self.link_counts["fills"] += 1
        echo = self._echoes.get(symbol)
        if echo is not None and order is not None:
            if order.purpose == "echo entry":
                echo.filled += quantity
            elif order.purpose == "echo exit":
                echo.exited += quantity

        # A buy covers shares sold short first; a sell past the shares held
        # opens a short.
        rest = quantity
        if side == "buy" and self._shorted.get(symbol):
            covered = min(rest, self._shorted[symbol])
            avg = self._short_cost[symbol] / self._shorted[symbol]
            self._shorted[symbol] -= covered
            self._short_cost[symbol] -= covered * avg
            if self._shorted[symbol] == 0:
                del self._shorted[symbol], self._short_cost[symbol]
            rest -= covered
        elif side == "sell" and quantity > max(before, 0):
            short = quantity - max(before, 0)
            self._shorted[symbol] = self._shorted.get(symbol, 0) + short
            self._short_cost[symbol] = self._short_cost.get(symbol, 0.0) + short * price

        if rest <= 0:
            pass    # bought back shares sold short
        elif side == "buy" and order is not None and order.purpose.startswith("fade"):
            pass    # restoring inventory sold ahead of the drop, not a new position
        elif side == "buy":
            self._bought[symbol] = self._bought.get(symbol, 0) + rest
            self._cost[symbol] = self._cost.get(symbol, 0.0) + rest * price
        elif self._bought.get(symbol):
            sold = min(rest, self._bought[symbol])
            avg = self._cost[symbol] / self._bought[symbol]
            self._bought[symbol] -= sold
            self._cost[symbol] -= sold * avg
            if self._bought[symbol] == 0:
                del self._bought[symbol], self._cost[symbol]

        # A limit order cannot execute at a worse price than its limit, so a
        # difference on the wrong side indicates an exchange-side error.
        tag, worse = "", False
        if order is not None:
            delta = price - order.price
            worse = delta > 0 if side == "buy" else delta < 0
            tag = f"  vs limit {delta:+.4f} ({order.purpose}, " \
                  f"{'taker' if order.taker else 'maker'})"
        held = self._bought.get(symbol, 0)
        avg_entry = self._cost[symbol] / held if held else 0.0
        short = self._shorted.get(symbol, 0)
        short_tag = (f", short {short} avg {self._short_cost[symbol] / short:.4f}"
                     if short else "")
        (logger.warning if worse else logger.info)(
            "FILL   #%d %-4s %3d %-6s @ %8.2f  notional %9.2f%s  "
            "| bought and held %d, avg entry %.4f%s",
            self._fills, side, quantity, symbol, price, quantity * price, tag,
            held, avg_entry, short_tag)
        self.journal.write(
            "fill", venue=self.venue, symbol=symbol, side=side, qty=quantity, price=price,
            purpose=order.purpose if order else None,
            taker=order.taker if order else None,
            position=self._ledger.get(symbol, 0), bought_held=held, avg_entry=avg_entry,
            short=short, pnl=self._pnl())

    def on_event(self, event: str, message: str, data: dict) -> None:
        """Auction state, fees, the event calendar and shocks."""
        self.trading_state.event(event, data)
        if event in ("TRADING_HALT", "MARKET_HALT"):
            # The venue leaves resting orders on the book through a halt and
            # fills them in the reopening at pre-halt prices (Nov 6: quotes
            # filled 0 s after NFLX, AMD and VLTA resumed). Pull them now;
            # cancels are accepted while halted. Re-entry comes after the settle.
            halted = data.get("symbol") if event == "TRADING_HALT" else None
            for order in list(self.orders):
                if halted is None or order.symbol == halted:
                    self._cancel(order, self._clock())
        if event != "AUCTION_INDICATIVE":       # sent every pre-open tick
            logger.info("EVENT  %-14s %s", event, message)
            self.journal.write("event", venue=self.venue, event=event, message=message,
                               data={k: v for k, v in data.items()
                                     if k in ("symbol", "pct", "affected", "market_wide",
                                              "revert_ticks", "offer_range", "offer_price",
                                              "shares", "ramp_ticks", "taker", "rebate")})
        if event == "SESSION_PREOPEN":
            self._preopen = True
        elif event == "AUCTION_RESULT":
            self._preopen = False
        elif event == "SESSION_OPEN":
            # Also the only open a seat that rejoins after the cross sees.
            self._preopen = False
            flags = (data.get("scenario") or {}).get("flags") or {}
            self._shorts_allowed = flags.get("shorts_allowed") is True
        elif event == "IPO_PRICED" and data.get("symbol") and data.get("offer_price"):
            symbol = data["symbol"]
            self._ipo_offer[symbol] = float(data["offer_price"])
            self._ipo_unbooked.add(symbol)
        elif event == "IPO_LISTED" and data.get("symbol") in self._ipo_unbooked:
            self._ipo_unbooked.discard(data["symbol"])
            logger.info("IPO    %s listed with no allocation booked for this "
                        "seat", data["symbol"])
        elif event == "FEE_SCHEDULE":
            self.taker = float(data.get("taker", self.taker))
            self.rebate = float(data.get("rebate", self.rebate))
        elif event == "CALENDAR":
            self._on_calendar(data)
        elif event == "CALENDAR_EVENT":
            ramp = int(data.get("ramp_ticks") or DEFAULT_RAMP_TICKS)
            overshoot = float(data.get("overshoot") or DEFAULT_OVERSHOOT)
            self._last_ramp = (ramp, overshoot)
            affected = data.get("affected") or (
                [data["symbol"]] if data.get("symbol") else [])
            pct = float(data.get("pct") or 0.0)
            for symbol in affected:
                self._on_move(symbol, ramp, overshoot, message, pct=pct)
            self._open_echoes(list(affected), pct, ramp)
        elif event == "SHOCK":
            # A teacher-injected move carries target prices, not a pct; the
            # venue ramps it like a calendar event (server.py, inject shock).
            ramp, overshoot = self._last_ramp
            prices = data.get("prices") or {}
            for symbol in data.get("affected") or list(prices):
                if symbol in prices:
                    self._on_move(symbol, ramp, overshoot, message,
                                  target=float(prices[symbol]))
        elif event == "FLASH":
            self._on_flash(data)

    # ── venue feedback (called by team.venue.TeamBot) ───────────────────

    def on_connect(self) -> None:
        """A (re)connection: whatever we had on the book is unknown now.

        The venue replays SESSION_PREOPEN to a seat that joins during the
        auction, so a pre-open flag from before the drop is not kept.
        """
        self.orders.clear()
        self._cancels.clear()
        self._preopen = False
        self._online = True
        self._market = None
        if self.link_feed:
            self.links.reset()
        self._link_orders.clear()

    def on_disconnect(self) -> None:
        """The link dropped: this venue's book is stale until it is back."""
        self._online = False
        self._market = None

    def on_ipo(self, symbol: str, lo: float, hi: float, shares: int,
               data: dict) -> tuple[int, float] | None:
        """Indicate IPO_SHARES at the top of the range, or pass for cash.

        The reasoning is with the IPO_* constants: a positive expected pop,
        a bid at `hi` that costs nothing in a cold book, and a size that
        leaves the team room under its share limit after allocation.
        """
        need = IPO_SHARES * hi * IPO_CASH_MARGIN
        cash = self._portfolio.cash if self._portfolio is not None else None
        if cash is not None and cash < need:
            logger.info("IPO    %s: pass — %d shares up to $%.2f needs $%.0f "
                        "with margin, cash is $%.0f", symbol, IPO_SHARES, hi,
                        need, cash)
            return None
        logger.info("IPO    %s: indicate %d of %d shares up to $%.2f (range "
                    "$%.2f-%.2f). Expected pop +15%% (venue: offer x "
                    "exp(N(12%%, 18%%))); top of range costs nothing if the "
                    "book is cold; team stays at 400 of 800 shares",
                    symbol, IPO_SHARES, shares, hi, lo, hi)
        self.journal.write("ipo_bid", venue=self.venue, symbol=symbol, qty=IPO_SHARES,
                           max_price=hi, offer_range=[lo, hi], offered=shares,
                           cash=self._portfolio.cash if self._portfolio is not None else None)
        return IPO_SHARES, hi

    def on_ack(self, order_id: str, symbol: str, side: str, price: float) -> None:
        self.orders.on_ack(order_id, symbol, side, price)

    def on_reject(self, code: str, message: str) -> None:
        """Count a venue error, reconcile the order, and back off."""
        now = self._clock()
        self.journal.write("reject", venue=self.venue, code=code, message=message,
                           counted=self._budget_rejects()
                           + (code not in (CANCEL_RACE, "RATE_LIMITED", *NOT_ORDER_ERRORS)))
        if code in NOT_ORDER_ERRORS:
            logger.warning("VENUE  %s: %s", code, message)
            return
        if code == "RATE_LIMITED":
            self._on_rate_limited(message, now)
            return
        order = self.orders.on_reject(code, message)
        if code == CANCEL_RACE:
            self.messages.not_found()
            logger.info("CANCEL %s: %s", code, message)
            return
        self.rejects[code] += 1
        total = self._budget_rejects()
        symbol = order.symbol if order else None
        if symbol:
            self._cooldown[symbol] = now + REJECT_COOLDOWN_SEC
        if code == "SYMBOL_HALTED" and symbol:
            self.trading_state.halted_reject(symbol, message)
        if code in ("SSR_RESTRICTED", "BORROW_UNAVAILABLE") and symbol:
            # The rule holds until the next open; retrying spends the budget.
            self._no_short.add(symbol)
        if code == "POSITION_LIMIT" and symbol in self._plans:
            self._plans[symbol].stop_buys = True
        logger.warning("REJECT #%d %s %s: %s", total, code, symbol or "-", message)
        if total >= REJECT_BUDGET and not self._stopped:
            self._stopped = True
            self.kill.trip(f"reject budget of {REJECT_BUDGET} reached")
            logger.error("REJECT budget of %d reached: no more orders this "
                         "session", REJECT_BUDGET)

    def take_cancels(self) -> list[tuple[str, str]]:
        """Cancels to send now, as (order_id, symbol), within the rate limit."""
        now = self._clock()
        out = []
        if now < self._paused_until:
            return out                  # the venue just said we are over quota
        while self._cancels and self._bucket.available(now):
            order = self._cancels.pop(0)
            if order not in list(self.orders) or order.order_id is None:
                continue
            self._bucket.take(now)
            order.cancel_sent_at = now
            out.append((order.order_id, order.symbol))
            logger.info("CANCEL %s %d %s @ %.2f (%s)", order.side, order.quantity,
                        order.symbol, order.price, order.purpose)
            self.journal.write("cancel", venue=self.venue, symbol=order.symbol,
                               side=order.side, qty=order.quantity, price=order.price,
                               purpose=order.purpose, order_id=order.order_id)
        return out

    def _on_rate_limited(self, message: str, now: float) -> None:
        """Over the team's message quota: back off for a tick, retry later.

        Not counted toward REJECT_BUDGET: week 7 grades quota rejections as a
        share of messages (under 5%), and stopping the seat for them would
        also stop its flash reactions. The venue answers an order with
        "...Slow your requoting..." and a cancel without it; a refused cancel
        is queued again so the order it was meant for is not forgotten.
        """
        self.rejects["RATE_LIMITED"] += 1
        self.messages.limited()
        self._paused_until = now + RATE_LIMIT_PAUSE_SEC
        is_order = "requot" in message.lower() or (
            "per tick" not in message
            and any(o.order_id is None for o in self.orders))
        if is_order:
            order = self.orders.on_reject("RATE_LIMITED", message)
            what = (f"order {order.side} {order.quantity} {order.symbol}"
                    if order else "order")
        else:
            sent = [o for o in self.orders if o.cancel_sent_at is not None]
            order = max(sent, key=lambda o: o.cancel_sent_at, default=None)
            if order is not None:
                order.cancel_sent_at = None
                self._cancels.append(order)
            what = f"cancel {order.symbol}" if order else "cancel"
        logger.warning("QUOTA  RATE_LIMITED %s (%d this session, %.1f%% of %d "
                       "messages): paused %.0fs", what, self.messages.rate_limited,
                       self.messages.limited_share * 100, self.messages.messages,
                       RATE_LIMIT_PAUSE_SEC)

    def _budget_rejects(self) -> int:
        """Rejects that count toward REJECT_BUDGET (quota answers do not)."""
        return sum(n for code, n in self.rejects.items() if code != "RATE_LIMITED")

    def on_book(self, symbol: str, mid: float) -> None:
        """A book update (team.venue.TeamBot): O(1) per rolling window, at
        most one mid per SAMPLE_SEC however fast the feed."""
        if not mid or mid <= 0:
            return
        self._book_feed = True
        if not self._sampler.due(symbol, self._clock()):
            return
        stats = self._stats.get(symbol)
        if stats is None:
            stats = self._stats[symbol] = {n: RollingWindow(n) for n in self.WINDOWS}
        for window in stats.values():
            window.push(mid)

    def _rolling(self, market, symbol: str, size: int) -> RollingWindow | None:
        """The last `size` mids of `symbol`.

        Live, the window is kept up to date by on_book in O(1) per update.
        Offline (tests, the backtester, the simulator) there is no book feed,
        so it is built from market.prices(): the same numbers, O(size).
        """
        if self._book_feed:
            return (self._stats.get(symbol) or {}).get(size)
        hist = market.prices(symbol)
        return RollingWindow(size, hist[-size:]) if hist else None

    def message_handled(self, seconds: float) -> None:
        self.message_time.add(seconds)

    def session_summary(self) -> None:
        """Hot path, message budget, cancel bill and flashes, in the log."""
        logger.info("HOTPATH %s", self.tick_time.report())
        logger.info("HOTPATH %s", self.tick_gap.report())
        logger.info("HOTPATH %s", self.message_time.report())
        logger.info("MSGS   %s", self.messages.report())
        logger.info("FLASH  %s", self.flash_log.report())
        logger.info("LINK   %s: %d leader moves, %d follower orders, %d filled",
                    self.venue, self.link_counts["cues"], self.link_counts["orders"],
                    self.link_counts["fills"])

    def _maybe_report(self) -> None:
        now = self._clock()
        if self._next_report is None:
            self._next_report = now + REPORT_EVERY_SEC
        elif now >= self._next_report:
            self._next_report = now + REPORT_EVERY_SEC
            self.session_summary()

    # ── the journal (team.journal) ──────────────────────────────────────

    def explain(self, symbol: str, **values) -> None:
        """The numbers behind the next order in `symbol`, for its journal line."""
        self._why[symbol] = values

    def _pnl(self) -> float | None:
        if self._portfolio is None or self._start_net_worth is None:
            return None
        return self._portfolio.net_worth(self._market) - self._start_net_worth

    def _risk_state(self, symbol: str | None = None) -> dict:
        state = {"halted": self._halted, "kill": self.kill.tripped,
                 "stopped": self._stopped, "rejects": self._budget_rejects(),
                 "open_orders": len(self.orders), "pnl": self._pnl()}
        if symbol is not None:
            state["position"] = self._ledger.get(symbol, self._position(symbol))
            state["traded"] = self._bought.get(symbol, 0) - self._shorted.get(symbol, 0)
            state["blocked"] = self.trading_state.blocked(symbol)
        return state

    def _journal_state(self) -> None:
        """A state line every STATE_EVERY_SEC: enough to rebuild the session."""
        if not self.journal.enabled or self._portfolio is None:
            return
        now = self._clock()
        if self._next_state is not None and now < self._next_state:
            return
        self._next_state = now + STATE_EVERY_SEC
        portfolio, market = self._portfolio, self._market
        self.journal.write(
            "state", venue=self.venue,
            net_worth=portfolio.net_worth(market), start_net_worth=self._start_net_worth,
            pnl=self._pnl(), cash=portfolio.cash,
            positions={s: int(q) for s, q in portfolio.positions.items() if q},
            traded={s: self._bought.get(s, 0) - self._shorted.get(s, 0)
                    for s in set(self._bought) | set(self._shorted)},
            open_orders=[{"symbol": o.symbol, "side": o.side, "qty": o.quantity,
                          "price": o.price, "purpose": o.purpose} for o in self.orders],
            risk=self._risk_state(), plans=sorted(self._plans),
            preopen=self._preopen, fills=self._fills,
            messages={"orders": self.messages.orders, "cancels": self.messages.cancels,
                      "rate_limited": self.messages.rate_limited},
            tick_us={"mean": self.tick_time.total / self.tick_time.count * 1e6
                     if self.tick_time.count else None,
                     "p99": (self.tick_time.percentile(99) or 0.0) * 1e6},
            flashes={"seen": self.flash_log.seen, "acted": len(self.flash_log.reactions)},
            links=dict(self.link_counts))

    # ── flashes (team.flash) ────────────────────────────────────────────

    def _on_flash(self, data: dict) -> None:
        parsed = parse_flash(data)
        self.flash_log.seen += 1
        if parsed is None:
            logger.warning("FLASH  unreadable event data %s", data)
            return
        symbol, pct, revert = parsed
        now = self._clock()
        if symbol in self.untradeable:
            return
        pre = start_price(data) or self._pre_flash_mid(symbol, pct)
        if not pre:
            logger.warning("FLASH  %s %+.2f%%: no price seen yet, nothing sent",
                           symbol, pct * 100)
            return
        old = self._flashes.get(symbol)
        if old is not None:
            entry = self._flash_order(symbol, old.side, "flash entry")
            if entry is not None and not entry.taker:
                self._cancel(entry, now)
        self._flashes[symbol] = FlashPlan(symbol=symbol, pct=pct, pre=pre, t0=now,
                                          revert_ticks=revert)
        self._flash_quiet[symbol] = now + QUIET_SEC
        logger.info("FLASH  %s %+.2f%% (reverts in %d ticks): pre-flash mid %.2f, "
                    "%s into it; strategy and stop-loss out of the name for %.0fs",
                    symbol, pct * 100, revert, pre,
                    "sell" if pct > 0 else "buy", QUIET_SEC)

    def _pre_flash_mid(self, symbol: str, pct: float) -> float | None:
        """Where the price was before the jump.

        The last tick's mid is at most one tick old, but the flashed book may
        already be in it; the longest rolling window's mean has at most a
        point or two of the jump in it. Take whichever is further from the
        jump.
        """
        last = self._last_mid.get(symbol) or (
            self._market.mid_price(symbol) if self._market is not None else None)
        stats = self._stats.get(symbol) or {}
        window = stats.get(max(stats)) if stats else None
        mean = window.mean if window is not None and len(window) else None
        candidates = [x for x in (last, mean) if x]
        if not candidates:
            return None
        return min(candidates) if pct > 0 else max(candidates)

    def flash_signal(self) -> Signal | None:
        """The entry for a flash that has just arrived, sent at once by
        team.venue.TeamBot instead of waiting for the next tick."""
        if self._market is None or self._portfolio is None or self._stopped:
            return None
        now = self._clock()
        for plan in self._flashes.values():
            if plan.entry_sent_at is None and not plan.done:
                signal = self._flash_entry(plan, now)
                if signal is not None:
                    return signal
        return None

    def _flash_order(self, symbol: str, side: str, purpose: str) -> Order | None:
        for order in self.orders:
            if order.symbol == symbol and order.side == side and order.purpose == purpose:
                return order
        return None

    def _flash_entry(self, plan: FlashPlan, now: float) -> Signal | None:
        if now >= plan.entry_until or self._halted or self._preopen:
            return None
        market, sym = self._market, plan.symbol
        bid, ask = market.best_bid(sym), market.best_ask(sym)
        side, price, take = entry_order(plan.pct, plan.pre, bid, ask,
                                        self.taker, self.rebate)
        qty = FLASH_SHARES
        if side == "buy":
            qty, why = self.limits.buy_quantity(
                qty, price, self._traded_value(sym, market),
                self._traded_gross(market),
                self._portfolio.net_worth(market))
            if why:
                self._note(sym, f"flash buy cut to {qty} by {why} limit")
        self.explain(sym, flash_pct=plan.pct, pre_flash=plan.pre, bid=bid, ask=ask,
                     take=take, reaction_ms=(now - plan.t0) * 1000)
        signal = self._place(sym, side, qty, price, now,
                             f"flash {plan.pct:+.2%} entry, pre-flash mid {plan.pre:.2f}",
                             taker=take, purpose="flash entry", allow_short=True,
                             second=True)
        if signal is not None:
            plan.entry_sent_at = now
            self.flash_log.reacted(now - plan.t0)
            logger.info("FLASH  %s order %.0f ms after the event",
                        sym, (now - plan.t0) * 1000)
        return signal

    def _flash_step(self, market, now: float) -> Signal | None:
        """Send, expire and close out the flash trades."""
        for sym, plan in list(self._flashes.items()):
            entry = self._flash_order(sym, plan.side, "flash entry")
            exit_ = self._flash_order(sym, plan.exit_side, "flash exit")
            if plan.entry_sent_at is None and now < plan.entry_until:
                signal = self._flash_entry(plan, now)
                if signal is not None:
                    return signal
            if entry is not None and now >= plan.entry_until and not entry.taker:
                self._cancel(entry, now)
            owed = plan.open_shares - (exit_.quantity if exit_ else 0)
            if owed > 0 and exit_ is None and now < plan.exit_until:
                price = exit_price(plan.exit_side, plan.pre,
                                   market.best_bid(sym), market.best_ask(sym))
                signal = self._place(sym, plan.exit_side, owed, price, now,
                                     "flash exit at the pre-flash mid", taker=False,
                                     purpose="flash exit", second=True)
                if signal is not None:
                    return signal
            if now >= plan.exit_until:
                if exit_ is not None:
                    self._cancel(exit_, now)
                if entry is not None and not entry.taker:
                    self._cancel(entry, now)
            finished = (entry is None and exit_ is None
                        and (now >= plan.exit_until
                             or (now >= plan.entry_until and plan.open_shares <= 0)))
            if finished:
                plan.done = True
                del self._flashes[sym]
                logger.info("FLASH  %s done: entry %s, %d filled, %d closed at the "
                            "pre-flash mid", sym,
                            "sent" if plan.entry_sent_at is not None else "not sent",
                            plan.filled, plan.exited)
        return None

    # ── lead-lag links (team.leadlag) ───────────────────────────────────

    def on_mark(self, symbol: str, mark: float) -> None:
        """A venue mark (team.venue.TeamBot): a leader's move raises a cue."""
        if not self.link_feed:
            return
        cue = self.links.on_mark(symbol, mark, self._clock())
        if cue is not None:
            self.link_counts["cues"] += 1
            logger.info("LINK   %s moved %+.1f bp: %s %s, echo %+.1f bp due in "
                        "%d ticks", symbol, cue.move * 1e4, cue.side,
                        cue.link.follower, cue.expected * 1e4, cue.link.lag)

    def _link_step(self, market, net_worth: float, now: float,
                   halted: bool) -> Signal | None:
        """Rest a small order in a follower before its echo; cancel it after.

        The order goes out even inside an event window: an earnings or econ
        ramp is when the leaders move most. A halted follower is refused by
        _place, and no new position is opened past the session loss limit.
        """
        for item in list(self._link_orders):
            order, until = item
            if order not in self.orders:
                self._link_orders.remove(item)
            elif now >= until:
                self._cancel(order, now)
        if halted:
            return None
        for cue in self.links.pending(now):
            symbol, side = cue.link.follower, cue.side
            route = ""
            if self.router is not None:
                seat, route = self.router.choose(symbol, side)
                if seat is not self:
                    continue
            touch = market.best_bid(symbol) if side == "buy" else market.best_ask(symbol)
            # A venue that charges makers (the house venue in open play on
            # Nov 19: -100 bp) bills every fill, so send the smallest order.
            qty = LINK_SHARES if self.rebate >= 0 else 1
            if side == "buy" and touch:
                qty, _ = self.limits.buy_quantity(
                    qty, touch, self._traded_value(symbol, market),
                    self._traded_gross(market), net_worth)
            self.explain(symbol, leader=cue.link.leader, leader_move_bp=cue.move * 1e4,
                         expected_bp=cue.expected * 1e4, lag_ticks=cue.link.lag,
                         echo_in_s=max(cue.echo_at - now, 0.0))
            signal = self._place(
                symbol, side, qty, touch, now,
                f"link: {cue.link.leader} {cue.move * 1e4:+.1f} bp, echo due in "
                f"{max(cue.echo_at - now, 0.0):.1f} s"
                + (f", on {self.venue}" if self.router is not None else ""),
                taker=False, purpose="link", allow_short=True, second=True)
            if signal is None:
                continue
            cue.sent = True
            self.link_counts["orders"] += 1
            if route:
                logger.info("ROUTE  %s %s %s", side, symbol, route)
            order = next(o for o in reversed(list(self.orders))
                         if o.purpose == "link" and o.symbol == symbol)
            self._link_orders.append((order, cue.echo_at + LINK_TICK_SEC))
            return signal
        return None

    def _open_echoes(self, affected: list[str], pct: float, ramp: int) -> None:
        """A leader's release: plan the follower trade (team.leadlag.EchoPlan)."""
        for plan in echo_plans(affected, pct, ramp, self._clock()):
            follower = plan.link.follower
            if follower in self.untradeable or follower in self._echoes:
                continue
            self._echoes[follower] = plan
            logger.info("ECHO   %s %+.2f%%: %s %s before the first echo in %d "
                        "ticks, out at tick %d; expected drift %.2f%%",
                        plan.link.leader, pct * 100, plan.side, follower,
                        plan.link.lag, ramp + plan.link.lag - 1,
                        plan.expected * 100)

    def _echo_step(self, market, net_worth: float, now: float,
                   halted: bool) -> Signal | None:
        """Enter the follower before the first echo; leave on the last one."""
        for symbol, plan in list(self._echoes.items()):
            entry = self._flash_order(symbol, plan.side, "echo entry")
            exit_ = self._flash_order(symbol, plan.exit_side, "echo exit")
            bid, ask = market.best_bid(symbol), market.best_ask(symbol)

            if not plan.entry_sent and now < plan.enter_until:
                if halted or not bid or not ask:
                    continue
                spread = (ask - bid) / ((ask + bid) / 2)
                if not plan.worth_it(spread, self.taker, EDGE_MARGIN):
                    plan.entry_sent = True
                    logger.info("ECHO   %s: drift %.2f%% does not clear the spread "
                                "%.2f%% and two fees of %.2f%% by %.2fx, no trade",
                                symbol, plan.expected * 100, spread * 100,
                                self.taker * 100, EDGE_MARGIN)
                    continue
                qty, price = ECHO_SHARES, (ask if plan.side == "buy" else bid)
                if plan.side == "buy":
                    # Sized as an event trade (EventLimits), like the ride.
                    held = (max(self._position(symbol), 0)
                            + self.orders.open_quantity(symbol, "buy"))
                    qty = min(qty, self.event_limits.ride_shares(
                        price, net_worth, held, 1.0))
                signal = self._place(symbol, plan.side, qty, price, now,
                                     f"echo entry: {plan.link.leader} "
                                     f"{plan.pct * 100:+.2f}%", taker=True,
                                     purpose="echo entry", allow_short=True,
                                     second=True)
                if signal is not None:
                    plan.entry_sent = True
                    return signal
                continue

            # An entry still resting once the echoes have begun missed the trade.
            if entry is not None and now >= plan.enter_until:
                self._cancel(entry, now)

            owed = plan.open_shares - (exit_.quantity if exit_ else 0)
            if now >= plan.exit_at and owed > 0 and exit_ is None:
                touch = bid if plan.exit_side == "sell" else ask
                if touch:
                    cross = 1 - ECHO_CROSS if plan.exit_side == "sell" else 1 + ECHO_CROSS
                    signal = self._place(symbol, plan.exit_side, owed, touch * cross,
                                         now, "echo exit: the last echo is in",
                                         taker=True, purpose="echo exit",
                                         allow_short=plan.exit_side == "sell",
                                         second=True)
                    if signal is not None:
                        return signal
            if now >= plan.give_up and exit_ is not None:
                self._cancel(exit_, now)

            if entry is None and exit_ is None and (
                    (now >= plan.enter_until and plan.open_shares <= 0)
                    or now >= plan.give_up):
                del self._echoes[symbol]
                logger.info("ECHO   %s done: %d filled, %d closed%s", symbol,
                            plan.filled, plan.exited,
                            "" if plan.open_shares <= 0 else
                            f"; {plan.open_shares} left to the seat's stop-loss")
        return None

    def route_quote(self, symbol: str, side: str) -> VenueQuote | None:
        """This venue's touch and fees for the router, or None when the
        venue cannot take the order now (offline, pre-open, halted, one-sided
        book, or nothing to sell here)."""
        market = self._market
        if (not self._online or market is None or self._preopen or self._stopped
                or self.trading_state.blocked(symbol)
                or self._clock() < self._paused_until):
            return None
        bid, ask = market.best_bid(symbol), market.best_ask(symbol)
        if not bid or not ask:
            return None
        if side == "sell" and self.sellable(symbol, allow_short=True) < 1:
            return None
        return VenueQuote(self.venue, bid, ask, self.taker, self.rebate)

    def _flash_quiet_now(self, symbol: str, now: float) -> bool:
        return symbol in self._flashes or self._flash_quiet.get(symbol, 0.0) > now

    def run(self) -> None:
        """Connect to the exchange and trade until interrupted."""
        from team.venue import TeamBot, venue_name
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(levelname)-7s %(message)s",
                            datefmt="%H:%M:%S")
        seat = os.environ.get("TEAM_ID", "trader")
        self.journal = journal_beside(_LOG_PATH.get(seat), seat)
        logger.info("JOURNAL %s", self.journal.path)
        urls, _ = exchange_urls()
        if len(urls) < 2:
            asyncio.run(TeamBot(self).run())
            return
        # Several venues: this seat runs its strategy on the first; one more
        # connection per other venue takes only the orders routed to it.
        seats = [self] + [RoutedSeat(limits=self.limits, clock=self._clock)
                          for _ in urls[1:]]
        router = Router(seats)
        feed = link_feed_index(urls)
        for i, (seat, url) in enumerate(zip(seats, urls)):
            seat.venue, seat.router = venue_name(url), router
            seat.links, seat.link_feed = self.links, i == feed
            seat.kill = self.kill           # one switch for the seat
            seat.journal = self.journal     # one journal, each line names its venue
        logger.info("ROUTE  %d venues: strategy on %s, routed orders also to %s; "
                    "link cues from %s", len(seats), self.venue,
                    ", ".join(s.venue for s in seats[1:]), seats[feed].venue)

        async def every_venue() -> None:
            await asyncio.gather(*(TeamBot(seat, url).run()
                                   for seat, url in zip(seats, urls)))
        asyncio.run(every_venue())

    # ── the strategy hook ───────────────────────────────────────────────

    def _signal(self, market, portfolio, net_worth: float, now: float,
                halted: bool) -> Signal | None:
        """The strategy. Return an order via `_quote()`, or None."""
        raise NotImplementedError

    # ── events ──────────────────────────────────────────────────────────

    def _on_calendar(self, data: dict) -> None:
        """The schedule (at the open) and the ~2-minute warnings."""
        tick = data.get("tick")
        if self._session_tick is None and tick is not None and not data.get("imminent"):
            self._session_tick = int(tick)     # the open-time announcement
        lead = float(data.get("announce_lead") or 120) * (2 if data.get("early") else 1)
        now = self._clock()
        ramp_sec = self._last_ramp[0] * EXCHANGE_TICK_SEC
        for ev in data.get("imminent") or []:
            fire_in = lead * EXCHANGE_TICK_SEC
            if self._session_tick is not None and tick is not None and "tick" in ev:
                counted = (self._session_tick + int(ev["tick"]) - int(tick)) * EXCHANGE_TICK_SEC
                # Joined mid-session, the open we saw was not the real one.
                if 0 <= counted <= 2 * lead * EXCHANGE_TICK_SEC:
                    fire_in = counted
            end = now + max(fire_in, 0.0) + 3 * ramp_sec + WINDOW_MARGIN_SEC
            key = "*" if ev.get("market_wide") or not ev.get("symbol") else ev["symbol"]
            start, old_end = self._windows.get(key, (now, end))
            self._windows[key] = (min(start, now), max(old_end, end))
            logger.info("EVENT  window %s: %s expected in %.0fs — quotes pulled, "
                        "no new strategy orders until %.0fs from now",
                        key, ev.get("kind", "event"), fire_in, end - now)

    def _on_move(self, symbol: str, ramp: int, overshoot: float, label: str, *,
                 pct: float | None = None, target: float | None = None) -> None:
        """Queue a fired event for `_open_plans` and owe it a reaction."""
        if symbol in self.untradeable or self._ipo_held(symbol):
            return            # not ours to trade; an IPO allocation has its own exit
        now = self._clock()
        pre = self._last_mid.get(symbol) or (
            self._market.mid_price(symbol) if self._market is not None else None)
        if not pre:
            logger.warning("EVENT  %s reaction: no price seen yet, nothing sent", symbol)
            return
        if pct is None:
            pct = target / pre - 1.0
        self._new_events.append({
            "symbol": symbol, "pct": pct, "pre": pre, "ramp": ramp,
            "overshoot": overshoot, "t0": now, "label": label})
        # A ramp longer than the expiry must still leave time to bid.
        wait = min(ramp * EXCHANGE_TICK_SEC, REACTION_EXPIRY_SEC / 2)
        reaction = Reaction(symbol=symbol, t0=now, start=now + wait,
                            settle=pre * (1 + pct), expires=now + REACTION_EXPIRY_SEC)
        self._reactions[symbol] = reaction
        self._cancel_others(symbol, now)
        logger.info("EVENT  %s reaction: cancel other orders; unless a plan "
                    "trades first, bid %d at no more than %.2f in %.0fs",
                    symbol, STARTER_QUANTITY, reaction.settle, wait)

    def _cancel_others(self, symbol: str, now: float) -> None:
        """Cancel this seat's resting orders in the name that no plan owns."""
        for order in self.orders:
            if order.symbol == symbol and not order.purpose.startswith((RIDE, FADE)):
                self._cancel(order, now)

    def _reaction_signal(self, market, now: float, halted: bool) -> Signal | None:
        """The fallback bid for events nothing else has traded since."""
        for symbol, r in list(self._reactions.items()):
            if self.trading_state.blocked(symbol):
                # The event's own move usually trips a halt longer than the
                # expiry: bid once trading resumes instead of never.
                self._reactions[symbol] = replace(
                    r, expires=max(r.expires, now + REACTION_EXPIRY_SEC))
                continue
            acted = self._last_order_at.get(symbol, -math.inf) >= r.t0
            if acted or now >= r.expires:
                del self._reactions[symbol]
                if not acted:
                    logger.warning("EVENT  %s reaction: expired after %.0fs, no "
                                   "order sent", symbol, now - r.t0)
                continue
            self._cancel_others(symbol, now)
            if now < r.start:
                continue
            if halted:
                del self._reactions[symbol]
                logger.info("EVENT  %s reaction: session loss limit, no new "
                            "position — the cancels are the reaction", symbol)
                continue
            # Makers pull their quotes for an event, so the book may be empty;
            # the bid then rests at the settle level on its own.
            bid = market.best_bid(symbol)
            price = min(bid, r.settle) if bid else r.settle
            signal = self._place(symbol, "buy", STARTER_QUANTITY, price,
                                 now, "event reaction", taker=False, purpose="reaction")
            if signal is not None:
                logger.info("EVENT  %s reaction: bid %d @ %.2f (settle %.2f)",
                            symbol, signal.quantity, signal.price, r.settle)
                return signal
        return None

    def _in_window(self, symbol: str, now: float) -> bool:
        """An event coming or playing out, or a flash: the strategy waits."""
        return self._in_event_window(symbol, now) or self._flash_quiet_now(symbol, now)

    def _in_event_window(self, symbol: str, now: float) -> bool:
        if symbol in self._plans:
            return True
        if self._ipo_held(symbol):
            return True       # the allocation is worked by _ipo_exit alone
        for key in (symbol, "*"):
            span = self._windows.get(key)
            if span and span[0] <= now <= span[1]:
                return True
        return False

    def _pull_quotes_in_windows(self, now: float) -> None:
        """Cancel resting strategy quotes in names with an event coming."""
        # Flashes are left out: a 2 s jump that walks back is not worth a
        # cancel fee per quote, and the flash trade sits beside the quote.
        for order in self.orders:
            if order.purpose == "quote" and self._in_event_window(order.symbol, now):
                self._cancel(order, now)

    def _open_plans(self, net_worth: float, halted: bool) -> None:
        """Turn the events that arrived since the last tick into plans."""
        events, self._new_events = self._new_events, []
        round_trip = 2 * self.taker
        for ev in events:
            symbol, pre, pct = ev["symbol"], ev["pre"], ev["pct"]
            mode = RIDE if pct > 0 else FADE
            edge = designed_edge(mode, pct, ev["overshoot"])
            fraction = size_fraction(edge, round_trip)
            why = (f"{symbol} {pct:+.2%}: {mode} edge {edge:.2%} vs round trip "
                   f"{round_trip:.2%}")
            if mode not in self.EVENT_MODES:
                logger.info("EVENT  %s — not this seat's leg", why)
                continue
            if fraction <= 0:
                logger.info("EVENT  %s — too small to pay the fee, no trade", why)
                continue
            if mode == RIDE:
                if halted:
                    logger.info("EVENT  %s — session loss limit, no new ride", why)
                    continue
                held = (max(self._position(symbol), 0)
                        + self.orders.open_quantity(symbol, "buy"))
                shares = self.event_limits.ride_shares(
                    pre * (1 + pct / 2), net_worth, held, fraction)
            else:
                shares = int(self.sellable(symbol, allow_short=True) * fraction)
                extra = (ev["overshoot"] - 1) * abs(pct)
                logger.info("EVENT  %s fade-extra leg edge %.2f%% — not traded",
                            symbol, extra * 100)
            if shares < 1:
                logger.info("EVENT  %s — no shares to trade", why)
                continue
            old = self._plans.pop(symbol, None)
            if old is not None:
                self.finished_plans.append(old)
            plan = EventPlan(symbol=symbol, mode=mode, pct=pct, pre=pre,
                             t0=ev["t0"], ramp_sec=ev["ramp"] * EXCHANGE_TICK_SEC,
                             overshoot=ev["overshoot"], target_shares=shares,
                             label=ev["label"])
            self._plans[symbol] = plan
            if mode == RIDE:
                logger.info("EVENT  %s — RIDE %d shares: buy up to %.2f, sell at "
                            "%.2f, stop half the move below entry", why, shares,
                            plan.buy_cap, plan.target)
            else:
                logger.info("EVENT  %s — FADE %d shares: sell down to %.2f, buy "
                            "back after %.0fs at no more than %.2f", why, shares,
                            plan.sell_floor, plan.ramp_sec, plan.rebuy_cap)

    def _event_signal(self, market, now: float, halted: bool) -> Signal | None:
        """Work the active plans, rides first, biggest positions first."""
        def priority(plan: EventPlan):
            return (plan.mode != RIDE, -self._position(plan.symbol))
        for plan in sorted(self._plans.values(), key=priority):
            step = self._ride_step if plan.mode == RIDE else self._fade_step
            self.explain(plan.symbol, plan=plan.mode, event_pct=plan.pct, pre=plan.pre,
                         bought=plan.bought, sold=plan.sold, label=plan.label)
            signal = step(plan, market, now, halted)
            if plan.done:
                self._finish(plan)
            if signal is not None:
                return signal
        return None

    def _finish(self, plan: EventPlan) -> None:
        self._plans.pop(plan.symbol, None)
        self.finished_plans.append(plan)
        logger.info("EVENT  %s %s done: bought %d, sold %d, gross P&L %+.2f",
                    plan.mode.upper(), plan.symbol, plan.bought, plan.sold,
                    plan.gross_pnl())

    def _ride_step(self, plan: EventPlan, market, now: float,
                   halted: bool) -> Signal | None:
        sym = plan.symbol
        bid, ask = market.best_bid(sym), market.best_ask(sym)
        live_buy = self.orders.live(sym, "buy")
        live_sell = self.orders.live(sym, "sell")
        held = plan.held

        # Risk exits: out of time, or the move is failing.
        if held > 0 and (now >= plan.deadline or (bid and bid <= plan.stop_price)):
            if live_buy:
                self._cancel(live_buy, now)
            if live_sell:
                if not live_sell.taker:
                    self._cancel(live_sell, now)
                return None
            why = "time" if now >= plan.deadline else "stop"
            return self._place(sym, "sell", held, bid, now,
                               f"ride exit ({why})", taker=True)

        # Peak already reached: take it.
        if held > 0 and bid and bid >= plan.target and not live_sell:
            return self._place(sym, "sell", held, bid, now,
                               "ride exit (target)", taker=True)

        if now < plan.entry_end:
            if halted or plan.stop_buys or live_buy:
                return None
            want = (plan.target_shares - plan.bought
                    - self.orders.open_quantity(sym, "buy"))
            if want > 0 and ask and ask <= plan.buy_cap:
                qty = min(want, self.event_limits.max_order_shares)
                return self._place(sym, "buy", qty, plan.buy_cap, now,
                                   "ride entry", taker=True)
            return None

        # Entry window over: drop any remainder, then offer at the target.
        if live_buy:
            self._cancel(live_buy, now)
            return None
        if held <= 0:
            if not live_sell:
                plan.done = True
            return None
        if live_sell is None:
            price = max(plan.target, ask or plan.target)
            return self._place(sym, "sell", held, price, now,
                               "ride exit (resting at target)", taker=False)
        return None

    def _fade_step(self, plan: EventPlan, market, now: float,
                   halted: bool) -> Signal | None:
        sym = plan.symbol
        bid, ask = market.best_bid(sym), market.best_ask(sym)
        live_buy = self.orders.live(sym, "buy")
        live_sell = self.orders.live(sym, "sell")

        if now < plan.rebuy_start:
            # Get out of the way of the drop, no lower than the floor.
            want = (plan.target_shares - plan.sold
                    - self.orders.open_quantity(sym, "sell"))
            if want > 0 and not live_sell and bid and bid >= plan.sell_floor:
                qty = min(want, self.event_limits.max_order_shares)
                return self._place(sym, "sell", qty, plan.sell_floor, now,
                                   "fade sell", taker=True, allow_short=True)
            return None

        if live_sell:
            self._cancel(live_sell, now)
            return None
        owed = plan.owed - self.orders.open_quantity(sym, "buy")
        if plan.owed <= 0:
            if not live_buy:
                plan.done = True
            return None

        if now >= plan.deadline:
            # The settle level never came: buy back at the touch anyway — the
            # sale was to step aside from the drop, not a view on the price.
            if live_buy and not live_buy.taker:
                self._cancel(live_buy, now)
                return None
            if live_buy or not ask or owed <= 0:
                return None
            return self._place(sym, "buy", min(owed, self.event_limits.max_order_shares),
                               ask, now, "fade rebuy (time)", taker=True)

        # Rest a bid at the touch, never above the settle level.
        if not bid:
            return None
        price = min(bid, plan.rebuy_cap)
        if live_buy:
            if not live_buy.taker and price > live_buy.price * (1 + QUOTE_DRIFT):
                self._cancel(live_buy, now)
            return None
        if owed <= 0:
            return None
        return self._place(sym, "buy", owed, price, now,
                           "fade rebuy (resting)", taker=False)

    # ── the other order sources ─────────────────────────────────────────

    def _stop_loss(self, market, portfolio, now: float) -> Signal | None:
        """Sell shares bought whose bid has fallen through the stop, or buy
        back shares sold short whose ask has risen through it."""
        for symbol in sorted(self._bought):
            if (symbol in self._plans or symbol in self._ipo_offer
                    or self._flash_quiet_now(symbol, now)):
                continue      # a flash drop is about to walk back: no stop
            bid = market.best_bid(symbol)
            avg = self._cost[symbol] / self._bought[symbol]
            if not self.limits.stop_hit(bid, avg):
                continue
            resting = self.orders.live(symbol, "sell")
            if resting is not None:
                if not resting.taker:
                    self._cancel(resting, now)   # free the shares, then sell
                continue
            qty = min(self._bought[symbol], self.sellable(symbol))
            if qty < 1:
                continue
            logger.warning("RISK   stop-loss %s: bid %.2f is %.2f%% below average "
                           "entry %.4f", symbol, bid, (1 - bid / avg) * 100, avg)
            return self._place(symbol, "sell", qty, bid, now, "stop-loss",
                               taker=True)
        for symbol in sorted(self._shorted):
            if symbol in self._plans or self._flash_quiet_now(symbol, now):
                continue
            ask = market.best_ask(symbol)
            avg = self._short_cost[symbol] / self._shorted[symbol]
            if not self.limits.short_stop_hit(ask, avg):
                continue
            resting = self.orders.live(symbol, "buy")
            if resting is not None:
                if not resting.taker:
                    self._cancel(resting, now)
                continue
            qty = min(self._shorted[symbol], max(-self._position(symbol), 0))
            if qty < 1:
                continue
            logger.warning("RISK   short stop %s: ask %.2f is %.2f%% above average "
                           "short entry %.4f", symbol, ask, (ask / avg - 1) * 100, avg)
            return self._place(symbol, "buy", qty, ask, now, "short stop",
                               taker=True)
        return None

    def _book_ipo(self, portfolio) -> None:
        """Book a priced deal's allocation at the offer once the venue's
        portfolio shows it (the allocation arrives with no fill)."""
        for symbol in list(self._ipo_unbooked):
            qty = int(portfolio.positions.get(symbol, 0))
            if qty < 1:
                continue
            self._ipo_unbooked.discard(symbol)
            offer = self._ipo_offer[symbol]
            self._bought[symbol] = self._bought.get(symbol, 0) + qty
            self._cost[symbol] = self._cost.get(symbol, 0.0) + qty * offer
            self._ledger[symbol] = qty
            logger.info("IPO    %s allocation %d @ %.2f booked (cost %.2f): "
                        "offered at %.2f once listed, stop %.2f", symbol, qty,
                        offer, qty * offer, offer * IPO_TAKE_PROFIT,
                        offer * (1 - IPO_STOP))

    def _ipo_exit(self, market, now: float) -> Signal | None:
        """Rest each allocation at the expected pop; sell at the bid if the
        listing falls through the IPO stop."""
        for symbol, offer in self._ipo_offer.items():
            held = min(self._bought.get(symbol, 0), max(self._position(symbol), 0))
            bid, ask = market.best_bid(symbol), market.best_ask(symbol)
            if held < 1 or not bid:
                continue                    # nothing held, or not listed yet
            resting = self.orders.live(symbol, "sell")
            if bid <= offer * (1 - IPO_STOP):
                if resting is not None:
                    if not resting.taker:
                        self._cancel(resting, now)
                    continue
                logger.warning("RISK   IPO stop %s: bid %.2f vs offer %.2f",
                               symbol, bid, offer)
                return self._place(symbol, "sell", held, bid, now, "ipo stop",
                                   taker=True)
            if resting is None:
                price = max(offer * IPO_TAKE_PROFIT, ask or 0.0)
                return self._place(symbol, "sell", held, price, now,
                                   "ipo exit", taker=False)
        return None

    def _starter(self, market, portfolio, net_worth: float, now: float,
                 halted: bool) -> Signal | None:
        """Small order that guarantees the session has a fill.

        A 5-share buy at the ask if the risk limits allow one; otherwise a
        sell of up to 5 shares already held, which reduces exposure and
        still fills.
        """
        if self._starter_attempts >= STARTER_MAX_ATTEMPTS:
            return None
        if (self._starter_sent_at is not None
                and now - self._starter_sent_at < STARTER_RETRY_SEC):
            return None
        label = f"starter {self._starter_attempts + 1}/{STARTER_MAX_ATTEMPTS}"

        if not halted:
            gross = self._traded_gross(market)
            for symbol in sorted(market.symbols()):
                ask = market.best_ask(symbol)
                if self._busy(symbol) or not ask:
                    continue
                qty, _ = self.limits.buy_quantity(
                    STARTER_QUANTITY, ask,
                    self._traded_value(symbol, market), gross, net_worth)
                if qty >= 1 and portfolio.can_buy(symbol, qty, ask):
                    signal = self._place(symbol, "buy", qty, ask, now, label,
                                         taker=True)
                    if signal:
                        return self._sent_starter(now, signal)

        held = sorted(((self._symbol_value(sym, market, portfolio), sym)
                       for sym, qty in portfolio.positions.items() if qty > 0),
                      reverse=True)
        for _, symbol in held:
            bid = market.best_bid(symbol)
            if self._busy(symbol) or not bid:
                continue
            signal = self._place(symbol, "sell", STARTER_QUANTITY, bid, now,
                                 label + ", buys blocked by risk limits",
                                 taker=True)
            if signal:
                return self._sent_starter(now, signal)
        return None

    def _sent_starter(self, now: float, signal: Signal) -> Signal:
        self._starter_attempts += 1
        self._starter_sent_at = now
        return signal

    # ── strategy order helpers ──────────────────────────────────────────

    def _quote(self, symbol: str, side: str, qty: int, now: float,
               reason: str, net_worth: float | None = None, *,
               allow_short: bool = False) -> Signal | None:
        """Rest a passive order at the touch, or keep the one already there.

        Buys are cut to the risk limits first. A resting quote whose touch
        has moved more than QUOTE_DRIFT away is cancelled and re-placed on a
        later tick.
        """
        market = self._market
        touch = market.best_bid(symbol) if side == "buy" else market.best_ask(symbol)
        if not touch:
            return None
        live = self.orders.live(symbol, side)
        if live is not None:
            if live.taker:
                return None
            away = (touch - live.price if side == "buy" else live.price - touch)
            if away > live.price * QUOTE_DRIFT:
                self._cancel(live, now)
            return None
        if side == "buy":
            qty, why = self.limits.buy_quantity(
                qty, touch, self._traded_value(symbol, market),
                self._traded_gross(market),
                net_worth if net_worth is not None
                else self._portfolio.net_worth(market))
            if why:
                self._note(symbol, f"buy cut to {qty} by {why} limit")
        return self._place(symbol, side, qty, touch, now, reason, taker=False,
                           purpose="quote", allow_short=allow_short)

    def _withdraw(self, symbol: str, side: str, now: float) -> None:
        """Cancel this side's resting strategy quote, if any."""
        live = self.orders.live(symbol, side)
        if live is not None and live.purpose == "quote":
            self._cancel(live, now)

    def min_edge(self) -> float:
        """Smallest expected move a strategy entry must clear.

        Entries and exits rest as maker orders (paid the rebate); the worst
        case is one leg paying the taker fee, e.g. a stop-loss exit.
        """
        return max(0.0, self.taker - self.rebate) * EDGE_MARGIN

    # ── the gate every order passes ─────────────────────────────────────

    def _place(self, symbol: str, side: str, qty: int, price: float | None,
               now: float, reason: str, *, taker: bool,
               purpose: str | None = None,
               allow_short: bool = False, second: bool = False) -> Signal | None:
        """Build an order the venue will accept, or return None.

        `second` lets a flash order rest beside this side's other order in
        the name (every other source keeps to one per symbol and side).
        """
        purpose = purpose or reason
        if self.kill.tripped:
            return None
        if (self._stopped or not price or qty < 1 or symbol in self.untradeable
                or self.trading_state.blocked(symbol)):
            return None
        if now < self._paused_until or now < self._cooldown.get(symbol, 0.0):
            return None
        if not second and self.orders.live(symbol, side) is not None:
            return None
        if not self._bucket.available(now):
            return None

        # Never cross our own resting order (self-trade prevention).
        other = self.orders.live(symbol, "sell" if side == "buy" else "buy")
        if other is not None and (price >= other.price if side == "buy"
                                  else price <= other.price):
            self._cancel(other, now)
            return None

        price = self._in_band(symbol, side, price)
        if side == "sell":
            qty = min(qty, self.sellable(symbol, allow_short))
        else:
            held = max(self._position(symbol), self._ledger.get(symbol, 0), 0)
            qty = min(qty, self.trading_state.cap(SEAT_MAX_SHARES) - held
                      - self.orders.open_quantity(symbol, "buy"))
            cash = self._portfolio.cash if self._portfolio is not None else 0.0
            room = cash / (1 + self.taker) - self.orders.open_buy_notional()
            qty = min(qty, int(room // price) if room > 0 else 0)
            if not purpose.startswith("fade"):
                qty = self._hard_gross_cut(symbol, qty, price)
        if qty < 1:
            return None

        self._bucket.take(now)
        self._last_order_at[symbol] = now
        self.orders.add(Order(symbol=symbol, side=side, price=price,
                              quantity=qty, sent_at=now,
                              purpose=purpose, taker=taker))
        logger.info("ORDER  %-4s %d %s @ %.2f %s (notional %.2f) — %s",
                    side, qty, symbol, price, "take" if taker else "rest",
                    qty * price, reason)
        self.journal.write("order", venue=self.venue, symbol=symbol, side=side,
                           qty=qty, price=price, taker=taker, purpose=purpose,
                           reason=reason, signal=self._why.pop(symbol, {}),
                           risk=self._risk_state(symbol))
        return Signal(symbol=symbol, side=side, quantity=qty, price=price)

    def _hard_gross_cut(self, symbol: str, qty: int, price: float) -> int:
        """Cut a buy so the seat's traded gross, resting buys included, stays
        under HARD_GROSS of net worth. Buying back a short only reduces it."""
        if self._portfolio is None or self._market is None:
            return qty
        covering = min(qty, self._shorted.get(symbol, 0))
        net_worth = self._portfolio.net_worth(self._market)
        room = (HARD_GROSS * net_worth - self._traded_gross(self._market)
                - self.orders.open_buy_notional())
        allowed = covering + (int(room // price) if room > 0 else 0)
        if allowed < qty:
            self._note(symbol, f"buy cut from {qty} to {max(allowed, 0)} by the "
                               f"{HARD_GROSS:.0%} hard gross limit")
            return max(allowed, 0)
        return qty

    def _kill_step(self, market, portfolio) -> None:
        """The kill switch is tripped: send nothing new and cancel every
        order still resting."""
        now = self._clock()
        self._market, self._portfolio = market, portfolio
        self.orders.expire(now)
        for order in list(self.orders):
            self._cancel(order, now)
        return None

    def _cancel(self, order: Order, now: float) -> None:
        """Queue a cancel, unless it could race a fill or is already sent."""
        if (order.order_id is None or order.cancel_sent_at is not None
                or order in self._cancels
                or self.orders.recently_filled(order.symbol, order.side, now)):
            return
        self._cancels.append(order)

    def sellable(self, symbol: str, allow_short: bool = False) -> int:
        """Shares that may be offered now: those held, plus the short room
        if `allow_short`, less the shares already offered."""
        venue = self._position(symbol)
        own = self._ledger.get(symbol, venue)
        room = self.short_room(symbol) if allow_short else 0
        cap = self.trading_state.cap(SEAT_MAX_SHARES)
        room = min(room, cap)
        return max(0, min(venue, own) + room - self.orders.open_quantity(symbol, "sell"))

    def short_room(self, symbol: str) -> int:
        """How far below flat this seat may sell `symbol` right now.

        MAX_SHORT shares, cut so the short is no bigger than the
        concentration limit allows a long, and all shorts together no bigger
        than the gross limit: a market-wide print fades every name at once.
        """
        if (not self.MAX_SHORT or not self._shorts_allowed
                or symbol in self._no_short or symbol in self._ipo_offer
                or symbol in self.untradeable
                or self._market is None or self._portfolio is None):
            return 0
        open_mid, mid = self._open_mid.get(symbol), self._market.mid_price(symbol)
        if not mid or (open_mid and mid <= open_mid * (1 - SSR_GUARD)):
            return 0
        net_worth = self._portfolio.net_worth(self._market)
        other_shorts = sum(
            max(-int(q), 0) * (self._market.mid_price(s) or 0.0)
            for s, q in self._portfolio.positions.items() if s != symbol)
        notional = min(self.limits.max_symbol * net_worth,
                       self.limits.max_gross * net_worth - other_shorts)
        return max(0, min(self.trading_state.cap(self.MAX_SHORT), int(notional // mid)))

    def _ipo_held(self, symbol: str) -> bool:
        return symbol in self._ipo_offer and bool(self._bought.get(symbol))

    def _in_band(self, symbol: str, side: str, price: float) -> float:
        mark = self.marks.get(symbol) or (
            self._market.mid_price(symbol) if self._market is not None else None)
        if mark:
            band = self.trading_state.band(PRICE_BAND)
            price = min(max(price, mark * (1 - band)), mark * (1 + band))
        # buys round down and sells up, so rounding never makes a price worse
        cents = price / TICK_SIZE
        cents = math.floor(cents + 1e-6) if side == "buy" else math.ceil(cents - 1e-6)
        return round(cents * TICK_SIZE, 2)

    # ── helpers ─────────────────────────────────────────────────────────

    def _busy(self, symbol: str) -> bool:
        """A symbol with any live order of ours, or an event coming."""
        return (self.orders.live(symbol, "buy") is not None
                or self.orders.live(symbol, "sell") is not None
                or self._in_window(symbol, self._clock()))

    def _position(self, symbol: str) -> int:
        if self._portfolio is None:
            return self._ledger.get(symbol, 0)
        return int(self._portfolio.positions.get(symbol, 0))

    def _sync_ledger(self, portfolio, now: float) -> None:
        """Adopt the venue's positions whenever they change, unless a fill
        arrived so recently that the update may not include it yet."""
        positions = dict(portfolio.positions)
        if positions != self._seen_positions and now - self._last_fill_at >= LEDGER_SETTLE_SEC:
            self._seen_positions = positions
            self._ledger = {s: int(q) for s, q in positions.items()}

    def _record_mids(self, market) -> None:
        for symbol in market.symbols():
            mid = market.mid_price(symbol)
            if mid:
                self._last_mid[symbol] = mid
                self._open_mid.setdefault(symbol, mid)

    @staticmethod
    def _has_server_state(portfolio, net_worth: float) -> bool:
        placeholder = _trader_config.STARTING_CASH
        return bool(portfolio.positions) or abs(net_worth - placeholder) > 1e-6

    @staticmethod
    def _symbol_value(symbol: str, market, portfolio) -> float:
        return abs(portfolio.positions.get(symbol, 0)) * (market.mid_price(symbol) or 0.0)

    def _traded_value(self, symbol: str, market) -> float:
        """What this seat has bought or shorted in `symbol` and still has
        on, at the mid. The venue's starting grant is not counted: on Nov 6
        it alone was 25% of trader_2's equity, past the 20% gross limit, so
        every buy was cut to 0, flash entries on drops included."""
        shares = self._bought.get(symbol, 0) + self._shorted.get(symbol, 0)
        return shares * (market.mid_price(symbol) or 0.0)

    def _traded_gross(self, market) -> float:
        return sum(self._traded_value(sym, market)
                   for sym in set(self._bought) | set(self._shorted))

    def _note(self, symbol: str, text: str) -> None:
        """Log a risk decision once, until it changes."""
        if self._last_note.get(symbol) != text:
            self._last_note[symbol] = text
            logger.info("RISK   %s: %s", symbol, text)


def link_feed_index(urls: list[str]) -> int:
    """Which venue's marks raise the lead-lag cues.

    LINK_FEED_URL if it is one of the venues: set it to the house venue,
    whose marks the links were measured on and which always has a book.
    Otherwise the first venue.
    """
    wanted = (os.environ.get("LINK_FEED_URL") or "").strip()
    return urls.index(wanted) if wanted in urls else 0


class RoutedSeat(BaseTrader):
    """This seat's connection to a second venue.

    It runs no strategy of its own: no starter, no event trades, no
    shorts. It keeps this venue's book, fees and positions, answers the
    router, and sends the orders routed here through the same gate as every
    other order (BaseTrader._place). It does bid in an IPO bookbuild held on
    its venue and works the allocation's exit, as the home seat does: the
    bookbuild may run on one venue only, and the bid is graded.
    """

    def _tick(self, market, portfolio) -> Signal | None:
        self.kill.poll()
        if self.kill.tripped:
            return self._kill_step(market, portfolio)
        if self._preopen or self._stopped:
            return None
        now = self._clock()
        self._market, self._portfolio = market, portfolio
        self.orders.expire(now)
        self._sync_ledger(portfolio, now)
        net_worth = portfolio.net_worth(market)
        if (self._start_net_worth is None
                and self._has_server_state(portfolio, net_worth)):
            self._start_net_worth = net_worth
        if (self._start_net_worth is not None
                and self.limits.kill_hit(net_worth, self._start_net_worth)):
            self.kill.trip(f"net worth {net_worth:,.2f} on {self.venue} is "
                           f"{self.limits.kill_loss:.0%} below the open "
                           f"({self._start_net_worth:,.2f})")
            return self._kill_step(market, portfolio)
        halted = (self._start_net_worth is not None
                  and self.limits.halted(net_worth, self._start_net_worth))
        self._book_ipo(portfolio)
        return (self._ipo_exit(market, now)
                or self._link_step(market, net_worth, now, halted))

    def flash_signal(self) -> None:
        return None

    def _open_echoes(self, affected: list[str], pct: float, ramp: int) -> None:
        """The echo trade belongs to the venue the strategy runs on."""


_LOG_PATH: dict[str, Path] = {}       # seat -> its text log, for the journal


def configure_logging(seat: str) -> Path:
    """Log to the console and to logs/<seat>_<timestamp>.log (the journal,
    team.journal, is the .jsonl with the same stem)."""
    logs = Path(__file__).resolve().parent.parent / "logs"
    logs.mkdir(exist_ok=True)
    path = logs / f"{seat}_{datetime.now():%Y%m%d_%H%M%S}.log"
    _LOG_PATH[seat] = path
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in (logging.StreamHandler(), logging.FileHandler(path, encoding="utf-8")):
        handler.setFormatter(fmt)
        root.addHandler(handler)
    return path
