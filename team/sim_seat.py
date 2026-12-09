"""
team/sim_seat.py — run a live seat inside the course simulator (SimSession).

The simulator speaks signal_fn(symbol, prices, history, book, portfolio)
and fills every order at once as a market order. It never calls on_fill,
sends no acks, cancels or FEE_SCHEDULE, and runs a whole session in
milliseconds. A live seat (team.base_trader.BaseTrader) counts on all of
those, so arena.as_signal_fn alone runs only its starter order: the seat's
message pacing is set in seconds, and 2,000 simulated ticks take about one.

SimSeat fills the gaps, and nothing else:

  * a clock that moves TICK_SEC per simulator tick (the length of the
    history), so pacing, holds and cooldowns run on session time;
  * the simulator's fees, sent once as a FEE_SCHEDULE event: a flat
    fee_rate on each trade, split evenly, so each side pays fee_rate / 2
    and nobody earns a rebate;
  * fills. Between two ticks only our own market order changes our
    portfolio, so the change in a position is that order's fill, and the
    change in cash gives the average price paid. It goes to on_fill;
  * order state. A market order never rests, so at each new tick the seat
    forgets its unacked orders and any cancels queued for them.

    from sim.session import SimSession
    from team.sim_seat import SimSeat
    SimSession().run(n_ticks=2000, seed=7, symbols=["AAPL", "NVDA", "TSLA"],
                     strategies=[("my_finale_bot", SimSeat())])
"""

from __future__ import annotations

from arena import as_signal_fn

from team.momentum_trader import MomentumTrader

TICK_SEC = 1.0          # the finale venue's tick
SIM_FEE_RATE = 0.001    # SimSession's default fee_rate (engine/sim/session.py)


class SimSeat:
    """A live seat (MomentumTrader by default) as a SimSession signal_fn."""

    def __init__(self, seat_cls=MomentumTrader, *, fee_rate: float = SIM_FEE_RATE,
                 tick_sec: float = TICK_SEC, **seat_kwargs) -> None:
        self.now = 0.0
        self.tick_sec = tick_sec
        self.fee_rate = fee_rate
        self.seat = seat_cls(clock=lambda: self.now, **seat_kwargs)
        self.seat.on_event("FEE_SCHEDULE", "simulator fees",
                           {"taker": fee_rate / 2, "rebate": 0.0})
        self._signal_fn = as_signal_fn(self.seat)
        self._tick: int | None = None
        self._positions: dict[str, int] = {}
        self._cash: float | None = None
        self.fills: list[tuple[str, str, int, float]] = []   # side, symbol, qty, price

    def __call__(self, symbol, prices, history, book, portfolio):
        tick = len(history)
        if tick != self._tick:          # the first call of a new tick
            self._tick = tick
            self.now = tick * self.tick_sec
            self._settle(portfolio)
        return self._signal_fn(symbol, prices, history, book, portfolio)

    def _settle(self, portfolio: dict) -> None:
        """Book what our last order did, then clear the seat's order state."""
        positions = {s: int(q) for s, q in (portfolio.get("positions") or {}).items()}
        cash = float(portfolio.get("cash", 0.0))
        if self._cash is not None:
            for symbol in sorted(set(positions) | set(self._positions)):
                delta = positions.get(symbol, 0) - self._positions.get(symbol, 0)
                if delta:
                    self._fill(symbol, delta, cash - self._cash)
        self._positions, self._cash = positions, cash
        self.seat.orders.clear()        # market orders never rest
        self.seat.take_cancels()        # so nothing is left to cancel

    def _fill(self, symbol: str, delta: int, cash_change: float) -> None:
        qty = abs(delta)
        if delta > 0:                   # paid price * qty plus half the fee
            side, price = "buy", -cash_change / (qty * (1 + self.fee_rate / 2))
        else:                           # received price * qty less half the fee
            side, price = "sell", cash_change / (qty * (1 - self.fee_rate / 2))
        self.fills.append((side, symbol, qty, price))
        self.seat.on_fill(side, symbol, qty, price)
