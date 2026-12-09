"""Regression tests for RUNBOOK.md, one block per scenario.

RB1  "My bot disconnected"
RB2  "The book disappeared / the price went stale"

Each test pins the action the run-book says the bot takes on its own, so a
change that breaks the run-book breaks CI. No network: the reconnect loop
gets a scripted serve(), a fake sleep and a fake clock.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from websockets.exceptions import ConnectionClosedError

from team.momentum_trader import MAX_HOLD_SEC, MomentumTrader
from team.reconnect import run_with_backoff
from team.risk import DROP_RESET_SEC, MAX_DROPS
from test_my_bot import Clock, FakeMarket, FakePortfolio, flat, trend, warmed

logging.disable(logging.CRITICAL)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def seat(clock, tmp_path) -> MomentumTrader:
    t = MomentumTrader(clock=clock)
    t.kill.kill_dir = tmp_path          # a stray KILL file in the repo cannot leak in
    return t


async def drive(outcomes, *, hold: float = 0.0):
    """run_with_backoff over scripted connections. Each one lasts `hold`
    seconds on the fake clock and ends with the next exception in
    `outcomes`; then the loop is cancelled. Returns (waits, drops)."""
    now, waits, drops = [0.0], [], []
    script = list(reversed(outcomes))

    async def serve():
        if not script:
            raise asyncio.CancelledError
        now[0] += hold
        raise script.pop()

    async def sleep(s):
        waits.append(s)

    with pytest.raises(asyncio.CancelledError):
        await run_with_backoff(serve, "home", sleep=sleep, clock=lambda: now[0],
                               rand=lambda: 0.5, on_drop=lambda: drops.append(1))
    return waits, drops


# ── RB1: my bot disconnected ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_rb1_a_drop_redials_with_doubling_waits_and_is_counted():
    waits, drops = await drive([ConnectionClosedError(None, None)] * 3)
    assert waits == [1.0, 2.0, 4.0]
    assert len(drops) == 3


@pytest.mark.asyncio
async def test_rb1_a_venue_that_refuses_us_backs_off_to_the_cap_and_is_not_a_drop():
    waits, drops = await drive([ConnectionRefusedError("down")] * 7)
    assert waits == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    assert drops == []                    # an outage cannot trip the drop counter


@pytest.mark.asyncio
async def test_rb1_a_link_that_held_resets_the_backoff():
    waits, _ = await drive([ConnectionClosedError(None, None)] * 3, hold=45.0)
    assert waits == [1.0, 1.0, 1.0]       # each connection was healthy for 45 s


def test_rb1_a_reconnect_forgets_the_orders_the_venue_pulled(seat, clock):
    m, p = FakeMarket({"AAA": trend()}), FakePortfolio(positions={"AAA": 25})
    seat.on_connect()
    warmed(seat, clock, m, p)
    assert seat.on_tick(m, p).side == "buy"
    assert seat.route_quote("AAA", "buy") is not None

    seat.on_disconnect()
    assert seat.route_quote("AAA", "buy") is None       # nothing routed to a dead link

    seat.on_connect()                                   # cancel-on-disconnect pulled the bid
    assert seat.orders.live("AAA", "buy") is None
    clock.t += 1
    again = seat.on_tick(m, p)
    assert again is not None and again.side == "buy"    # re-quoted, not waiting on a ghost


def test_rb1_six_drops_in_five_minutes_stop_the_seat_until_the_link_holds(seat, clock):
    m, p = FakeMarket({"AAA": trend()}), FakePortfolio(positions={"AAA": 25})
    warmed(seat, clock, m, p)
    for _ in range(MAX_DROPS):
        seat.kill.on_disconnect("home")
        clock.t += 10
    assert seat.kill.tripped and not seat.kill.flatten  # stop, but do not dump
    for _ in range(3):
        assert seat.on_tick(m, p) is None
        clock.t += 1

    clock.t += DROP_RESET_SEC                           # two quiet minutes
    s = seat.on_tick(m, p)
    assert not seat.kill.tripped
    assert s is not None and s.side == "buy"


# ── RB2: the book disappeared / the price went stale ─────────────────────

def test_rb2_an_empty_book_sends_nothing_and_keeps_the_position(seat, clock):
    m, p = FakeMarket({"AAA": trend()}), FakePortfolio(positions={"AAA": 25})
    warmed(seat, clock, m, p)
    m.vanish()
    for _ in range(int(MAX_HOLD_SEC) + 30):             # longer than any exit timer
        assert seat.on_tick(m, p) is None
        clock.t += 1
    assert p.positions == {"AAA": 25}


def test_rb2_a_frozen_touch_blocks_new_entries_until_it_moves(seat, clock):
    # AAA takes the starter; XYZ is the name whose quotes freeze
    m = FakeMarket({"AAA": flat(), "XYZ": flat()}, bid=99.95, ask=100.05)
    p = FakePortfolio()
    warmed(seat, clock, m, p)
    assert seat.on_tick(m, p) is None                   # flat: no view yet
    clock.t += 61                                       # the touch has not moved since

    m.books["XYZ"] = trend()                            # the prints say "uptrend" ...
    assert seat.on_tick(m, p) is None                   # ... but the quotes are frozen
    assert "XYZ" in seat._stale_names

    m.restore()                                         # quotes move with the mid again
    clock.t += 1
    s = seat.on_tick(m, p)
    assert (s.symbol, s.side) == ("XYZ", "buy")
    assert "XYZ" not in seat._stale_names


def test_rb2_a_frozen_touch_still_lets_a_position_out(seat, clock):
    m = FakeMarket({"AAA": flat(), "XYZ": flat()}, bid=99.95, ask=100.05)
    p = FakePortfolio(positions={"XYZ": 10})
    warmed(seat, clock, m, p)
    seat.on_fill("buy", "XYZ", 10, 100.0)
    clock.t += 2
    assert seat.on_tick(m, p) is None
    clock.t += MAX_HOLD_SEC + 1                         # frozen all this time
    s = seat.on_tick(m, p)
    assert "XYZ" in seat._stale_names
    assert (s.symbol, s.side, s.quantity) == ("XYZ", "sell", 10)
