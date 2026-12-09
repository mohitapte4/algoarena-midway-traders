"""HW 9: the finale seat (trader_1, team.momentum_trader) under test.

No network: every test runs on hand-built inputs, hand-written fakes or the
course simulator in-process. Grouped as the brief lists them:

  1. signal math on hand-built inputs (pure functions)
  2. position and P&L accounting
  3. the edge cases that kill live bots: empty book, one-sided book, zero
     and NaN prices, no cash, a None from on_tick
  4. async: the kill switch, awaited
  5. failure injection: the book vanishes mid-session, then comes back
  6. the seat inside the simulator, and determinism under a seed
  7. the risk guard: position and gross limits, and the daily-loss stop
     that flattens and then stays stopped

    PYTHONPATH=engine:. python -m pytest tests/test_my_bot.py -q
"""

from __future__ import annotations

import asyncio
import logging
import math

import pytest

from sim.session import SimSession
from team.base_trader import FLATTEN
from team.momentum_trader import BUFFER, LONG_WINDOW, QUANTITY, MomentumTrader, crossover
from team.risk import RiskLimits
from team.rolling import RollingWindow
from team.sim_seat import SIM_FEE_RATE, SimSeat

logging.disable(logging.CRITICAL)

NAN = float("nan")
NW = 300_000.0
DEFAULT = object()          # "use mid ± half the spread"


# ── hand-written fakes (not mocks) with the surface on_tick reads ─────────

class FakeMarket:
    """Books as mid histories; `bid`/`ask` override the touch (None: empty)."""

    def __init__(self, books: dict[str, list[float]] | None = None,
                 bid=DEFAULT, ask=DEFAULT, half_spread: float = 0.05) -> None:
        self.books = books if books is not None else {"AAA": trend()}
        self.bid, self.ask, self.half = bid, ask, half_spread

    def symbols(self) -> list[str]:
        return list(self.books)

    def prices(self, s: str) -> list[float]:
        return list(self.books.get(s, []))

    def mid_price(self, s: str) -> float | None:
        return self.books[s][-1] if self.books.get(s) else None

    def best_bid(self, s: str) -> float | None:
        if self.bid is not DEFAULT:
            return self.bid
        mid = self.mid_price(s)
        return None if mid is None else mid - self.half

    def best_ask(self, s: str) -> float | None:
        if self.ask is not DEFAULT:
            return self.ask
        mid = self.mid_price(s)
        return None if mid is None else mid + self.half

    def vanish(self) -> None:
        """The market maker died with cancel-on-disconnect on: no touch."""
        self.bid = self.ask = None

    def restore(self) -> None:
        self.bid = self.ask = DEFAULT


class FakePortfolio:
    def __init__(self, cash: float = NW, positions: dict | None = None,
                 net_worth: float = NW) -> None:
        self.cash = cash
        self.positions = dict(positions if positions is not None else {"ZZZ": 6})
        self.nw = net_worth

    def net_worth(self, _market=None) -> float:
        return self.nw

    def can_buy(self, s: str, qty: int, px: float) -> bool:
        return self.cash >= px * qty * 1.001

    def can_sell(self, s: str, qty: int) -> bool:
        return self.positions.get(s, 0) >= qty


class Clock:
    def __init__(self, t: float = 1_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def trend(n: int = LONG_WINDOW + 5, px: float = 100.0, step: float = 0.001) -> list[float]:
    """A steady trend on the cent grid, like a real book."""
    return [round(px * (1 + step) ** i, 2) for i in range(n)]


def flat(n: int = LONG_WINDOW + 5, px: float = 100.0) -> list[float]:
    return [px] * n


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def seat(clock) -> MomentumTrader:
    return MomentumTrader(clock=clock)


def warmed(seat, clock, market, portfolio):
    """The seat after its starter order filled: the strategy is live."""
    s = seat.on_tick(market, portfolio)
    assert s is not None and "starter" in seat.orders.live(s.symbol, s.side).purpose
    seat.on_fill(s.side, s.symbol, s.quantity, s.price)
    clock.t += 1
    return seat


# ── 1. signal math on hand-built inputs ───────────────────────────────────

@pytest.mark.parametrize("short_ma,long_ma,buffer,expected", [
    (100.31, 100.0, 0.003, 1),          # 0.31% above: an uptrend
    (99.69, 100.0, 0.003, -1),          # 0.31% below: a downtrend
    (100.2, 100.0, 0.003, 0),           # inside the band: no call
    (100.0, 100.0, 0.003, 0),
    (100.2, 100.0, 0.001, 1),           # the same gap is a call on a tighter band
    (NAN, 100.0, 0.003, 0),             # a NaN average is no call, not a crash
    (100.0, NAN, 0.003, 0),
    (math.inf, 100.0, 0.003, 0),
    (101.0, 0.0, 0.003, 0),             # no long average yet
])
def test_crossover_calls_the_trend_only_outside_the_band(short_ma, long_ma, buffer, expected):
    assert crossover(short_ma, long_ma, buffer) == expected


def test_crossover_is_strict_at_the_band_edge():
    assert crossover(100.0 * (1 + BUFFER), 100.0) == 0
    assert crossover(100.0 * (1 + BUFFER) + 1e-6, 100.0) == 1


def test_rolling_window_matches_the_hand_computation():
    w = RollingWindow(3, [1.0, 2.0, 3.0])
    assert w.full and w.mean == pytest.approx(2.0)
    w.push(4.0)                                   # the window is now 2, 3, 4
    assert w.mean == pytest.approx(3.0)
    assert w.pstdev == pytest.approx(math.sqrt(2.0 / 3.0))


def test_an_uptrend_bids_at_the_touch_and_a_downtrend_offers(seat, clock):
    m, p = FakeMarket({"AAA": trend()}), FakePortfolio(positions={"AAA": 25})
    warmed(seat, clock, m, p)
    s = seat.on_tick(m, p)
    assert (s.side, s.symbol, s.quantity) == ("buy", "AAA", QUANTITY)
    assert s.price == pytest.approx(m.best_bid("AAA"))       # rests, never crosses
    assert not seat.orders.live("AAA", "buy").taker          # a maker quote

    down = MomentumTrader(clock=clock)
    m2 = FakeMarket({"AAA": trend(step=-0.001)})
    warmed(down, clock, m2, p)
    s2 = down.on_tick(m2, p)
    assert (s2.side, s2.symbol) == ("sell", "AAA")
    assert s2.price == pytest.approx(m2.best_ask("AAA"))


# ── 2. position and P&L accounting ────────────────────────────────────────

def test_fills_keep_the_position_and_the_average_entry(seat):
    seat.on_fill("buy", "AAA", 10, 100.0)
    seat.on_fill("buy", "AAA", 10, 102.0)
    assert seat._bought["AAA"] == 20
    assert seat._cost["AAA"] / seat._bought["AAA"] == pytest.approx(101.0)
    seat.on_fill("sell", "AAA", 5, 105.0)          # a sale keeps the average
    assert seat._bought["AAA"] == 15
    assert seat._cost["AAA"] / seat._bought["AAA"] == pytest.approx(101.0)
    assert seat._ledger["AAA"] == 15


def test_selling_past_the_position_opens_a_short_at_its_own_price(seat):
    seat.on_fill("buy", "AAA", 5, 100.0)
    seat.on_fill("sell", "AAA", 8, 101.0)          # 5 closed, 3 short at 101
    assert "AAA" not in seat._bought
    assert seat._shorted["AAA"] == 3
    assert seat._short_cost["AAA"] / seat._shorted["AAA"] == pytest.approx(101.0)
    seat.on_fill("buy", "AAA", 3, 99.0)            # covered
    assert "AAA" not in seat._shorted and seat._ledger["AAA"] == 0


def test_pnl_is_net_worth_against_the_open(seat, clock):
    m, p = FakeMarket(), FakePortfolio()
    warmed(seat, clock, m, p)
    p.nw = NW + 1_234.5
    seat.on_tick(m, p)
    assert seat._pnl() == pytest.approx(1_234.5)


@pytest.mark.parametrize("side,qty,price", [("buy", 10, 50.0), ("sell", 7, 123.45)])
def test_the_sim_adapter_prices_a_fill_from_the_cash_it_moved(side, qty, price):
    adapter = SimSeat()
    half_fee = SIM_FEE_RATE / 2 * price * qty
    cash_change = -(price * qty + half_fee) if side == "buy" else price * qty - half_fee
    adapter._fill("AAA", qty if side == "buy" else -qty, cash_change)
    assert adapter.fills[-1][:3] == (side, "AAA", qty)
    assert adapter.fills[-1][3] == pytest.approx(price)


# ── 3. the edge cases that kill live bots ─────────────────────────────────

def test_an_empty_book_sends_nothing(seat):
    m = FakeMarket({"AAA": trend()}, bid=None, ask=None)
    p = FakePortfolio(positions={"AAA": 25})
    assert seat.on_tick(m, p) is None


@pytest.mark.parametrize("bid,ask,side", [
    (99.95, None, "sell"),       # bids only: it can still sell what it holds
    (None, 100.05, "buy"),       # asks only: it can still buy
], ids=["bids-only", "asks-only"])
def test_a_one_sided_book_trades_only_the_side_that_is_there(seat, bid, ask, side):
    m = FakeMarket({"AAA": flat()}, bid=bid, ask=ask)
    s = seat.on_tick(m, FakePortfolio(positions={"AAA": 25}))
    assert s.side == side
    assert s.price == (bid if side == "sell" else ask)


@pytest.mark.parametrize("bad", [0.0, NAN, math.inf, -1.0], ids=["zero", "nan", "inf", "negative"])
def test_a_zero_or_nan_price_never_becomes_an_order(seat, clock, bad):
    m = FakeMarket({"AAA": [bad] * (LONG_WINDOW + 5)}, bid=bad, ask=bad)
    p = FakePortfolio(positions={"AAA": 25})
    for _ in range(3):
        assert seat.on_tick(m, p) is None
        clock.t += 1


def test_no_cash_means_no_buy(seat):
    m = FakeMarket({"AAA": trend()})
    s = seat.on_tick(m, FakePortfolio(cash=0.0, positions={}))
    assert s is None


def test_a_bot_returning_none_is_harmless_to_the_session():
    quiet = lambda *_: None                        # noqa: E731
    board = SimSession().run(n_ticks=200, seed=3, verbose=False, symbols=["AAPL"],
                             strategies=[("quiet", quiet)]).leaderboard
    row = next(r for r in board if r["team_id"] == "quiet")
    assert row["net_worth"] == pytest.approx(row["cash"]) and not row["positions"]


# ── 4. async: the kill switch, awaited ────────────────────────────────────

@pytest.mark.asyncio
async def test_a_tripped_kill_switch_disarms_the_seat(seat, clock):
    m, p = FakeMarket({"AAA": trend()}), FakePortfolio(positions={"AAA": 25})
    warmed(seat, clock, m, p)
    seat.kill.trip("human (test)")
    await asyncio.sleep(0)                         # a real await, so the marker counts
    for _ in range(3):
        assert seat.on_tick(m, p) is None          # a strong uptrend, and nothing
        clock.t += 1


# ── 5. failure injection ─────────────────────────────────────────────────

def test_the_book_vanishing_mid_session_returns_none_then_recovers(seat, clock):
    m, p = FakeMarket({"AAA": trend()}), FakePortfolio(positions={"AAA": 25})
    warmed(seat, clock, m, p)
    m.vanish()
    m.books["AAA"] = m.books["AAA"][:-1] + [NAN]   # and the last print is garbage
    for _ in range(5):
        assert seat.on_tick(m, p) is None
        clock.t += 1
    m.restore()
    m.books["AAA"] = trend()
    s = seat.on_tick(m, p)
    assert s is not None and s.side == "buy"       # trading again once it is back


@pytest.mark.parametrize("bad", [NAN, math.inf, 0.0, -5.0], ids=["nan", "inf", "zero", "negative"])
def test_a_bad_mid_on_the_live_feed_never_reaches_the_averages(seat, clock, bad):
    for _ in range(LONG_WINDOW):
        seat.on_book("AAA", 100.0)
        clock.t += 1
    seat.on_book("AAA", bad)                       # one garbage print
    clock.t += 1
    for _ in range(3):
        seat.on_book("AAA", 100.0)
        clock.t += 1
    window = seat._rolling(None, "AAA", LONG_WINDOW)
    assert window.full and window.mean == pytest.approx(100.0)


# ── 6. the seat inside the simulator ─────────────────────────────────────

def run_sim(seed: int, ticks: int = 400, bot=None, symbols=("AAPL",)):
    return SimSession().run(n_ticks=ticks, seed=seed, verbose=False,
                            strategies=[("my_bot", bot or SimSeat())],
                            symbols=list(symbols))


def test_the_finale_seat_survives_a_simulated_session():
    bot = SimSeat()
    board = {r["team_id"]: r for r in run_sim(seed=3, ticks=600, bot=bot,
                                               symbols=("AAPL", "TSLA")).leaderboard}
    assert "my_bot" in board and board["my_bot"]["net_worth"] > 0
    assert len(bot.fills) >= 2                      # the starter, and the strategy
    assert not bot.seat.kill.tripped


def test_session_is_deterministic_under_a_seed():
    a = run_sim(seed=3, symbols=("AAPL", "TSLA")).leaderboard
    b = run_sim(seed=3, symbols=("AAPL", "TSLA")).leaderboard
    assert [r["net_worth"] for r in a] == [r["net_worth"] for r in b]


# ── 7. the risk guard ────────────────────────────────────────────────────

@pytest.mark.parametrize("held,expected_qty,binding", [
    (0.0, 50, ""),                     # 50 x $100 = $5,000: inside every limit
    (14_000.0, 10, "concentration"),   # 5% of $300k = $15k a name: room for 10
    (15_500.0, 0, "concentration"),    # already past it: nothing
])
def test_the_position_limit_per_symbol_cuts_a_buy(held, expected_qty, binding):
    assert RiskLimits().buy_quantity(50, 100.0, held, held, NW) == (expected_qty, binding)


@pytest.mark.parametrize("gross,expected_qty", [(0.0, 50), (59_000.0, 10), (61_000.0, 0)])
def test_the_gross_notional_limit_cuts_a_buy(gross, expected_qty):
    qty, binding = RiskLimits().buy_quantity(50, 100.0, 0.0, gross, NW)
    assert qty == expected_qty
    assert binding == ("" if expected_qty == 50 else "gross exposure")


@pytest.mark.parametrize("loss,trips", [(0.019, False), (0.0201, True)])
def test_the_daily_loss_stop_trips_at_two_percent(seat, clock, loss, trips):
    m, p = FakeMarket({"AAA": flat()}), FakePortfolio(positions={"AAA": 25})
    warmed(seat, clock, m, p)
    p.nw = NW * (1 - loss)
    seat.on_tick(m, p)
    assert seat.kill.tripped is trips


def test_the_daily_loss_stop_flattens_then_stays_stopped(seat, clock):
    m, p = FakeMarket({"AAA": trend(), "BBB": flat(px=50.0)}), FakePortfolio(
        positions={"AAA": 25, "BBB": -4})
    warmed(seat, clock, m, p)
    p.nw = NW * 0.97                                     # 3% down: past the line

    sell = seat.on_tick(m, p)                            # 1. close the long
    assert (sell.side, sell.symbol, sell.quantity) == ("sell", "AAA", 25)
    assert sell.price == pytest.approx(m.best_bid("AAA"))   # crosses the touch
    assert seat.orders.live("AAA", "sell").purpose == FLATTEN
    seat.on_fill("sell", "AAA", 25, sell.price)
    p.positions["AAA"] = 0
    clock.t += 1

    cover = seat.on_tick(m, p)                           # 2. buy back the short
    assert (cover.side, cover.symbol, cover.quantity) == ("buy", "BBB", 4)
    assert cover.price == pytest.approx(m.best_ask("BBB"))
    seat.on_fill("buy", "BBB", 4, cover.price)
    p.positions["BBB"] = 0

    p.nw = NW * 1.05                                     # 3. even a recovery...
    for _ in range(5):                                   # ...and a strong uptrend
        clock.t += 10
        assert seat.on_tick(m, p) is None
    assert seat.kill.tripped


def test_the_loss_stop_runs_before_any_signal_logic(seat, clock, monkeypatch):
    m, p = FakeMarket({"AAA": trend()}), FakePortfolio(positions={"AAA": 25})
    warmed(seat, clock, m, p)

    def boom(*_a, **_k):
        raise AssertionError("signal logic ran past the daily-loss stop")
    for hook in ("_signal", "_flash_step", "_finale_step", "_event_signal", "_starter"):
        monkeypatch.setattr(seat, hook, boom)
    p.nw = NW * 0.97
    s = seat.on_tick(m, p)
    assert s.side == "sell" and seat.orders.live("AAA", "sell").purpose == FLATTEN
