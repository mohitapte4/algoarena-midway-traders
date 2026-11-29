"""Tests for team.momentum_trader and team.risk (no network)."""

from __future__ import annotations

import logging

import pytest

from team.base_trader import QUOTE_DRIFT, STARTER_MAX_ATTEMPTS, STARTER_RETRY_SEC
from team.momentum_trader import LONG_WINDOW, MomentumTrader
from team.risk import RiskLimits

logging.disable(logging.CRITICAL)


# ── fakes with the same read surface on_tick is documented against ─────────

class FakeMarket:
    def __init__(self, books: dict[str, list[float]], half_spread: float = 0.05) -> None:
        self.books = books              # symbol -> mid history, oldest first
        self.half = half_spread

    def symbols(self) -> list[str]:
        return list(self.books)

    def prices(self, s: str) -> list[float]:
        return list(self.books[s])

    def mid_price(self, s: str) -> float | None:
        return self.books[s][-1] if self.books.get(s) else None

    def best_bid(self, s: str) -> float | None:
        mid = self.mid_price(s)
        return None if mid is None else mid - self.half

    def best_ask(self, s: str) -> float | None:
        mid = self.mid_price(s)
        return None if mid is None else mid + self.half


class FakePortfolio:
    def __init__(self, cash: float = 300_000.0, positions: dict | None = None,
                 net_worth: float | None = None) -> None:
        self.cash = cash
        self.positions = dict(positions if positions is not None else {"ZZZ": 6})
        self.nw = net_worth if net_worth is not None else cash

    def net_worth(self, _market) -> float:
        return self.nw

    def can_buy(self, s: str, qty: int, px: float) -> bool:
        return self.cash >= px * qty * 1.001

    def can_sell(self, s: str, qty: int) -> bool:
        return self.positions.get(s, 0) >= qty


class Clock:
    def __init__(self) -> None:
        self.t = 1_000.0

    def __call__(self) -> float:
        return self.t


def flat(n: int = LONG_WINDOW + 5, px: float = 100.0) -> list[float]:
    return [px] * n


def trend(n: int = LONG_WINDOW + 5, px: float = 100.0, step: float = 0.001) -> list[float]:
    return [px * (1 + step) ** i for i in range(n)]


def make(books, portfolio=None, limits=None):
    clock = Clock()
    return MomentumTrader(limits=limits, clock=clock), FakeMarket(books), \
        portfolio or FakePortfolio(), clock


def filled_trader(books, portfolio=None, limits=None):
    """A trader whose starter order has already filled."""
    t, m, p, c = make(books, portfolio, limits)
    s = t.on_tick(m, p)
    t.on_fill("buy", s.symbol, s.quantity, s.price)
    c.t += 1
    return t, m, p, c


# ── RiskLimits ──────────────────────────────────────────────────────────────

def test_halted_only_after_loss_limit():
    r = RiskLimits()
    assert not r.halted(99_100, 100_000)
    assert r.halted(98_900, 100_000)
    assert not r.halted(50_000, None)


def test_buy_quantity_binding_limit():
    r = RiskLimits()
    assert r.buy_quantity(5, 100.0, 0, 0, 300_000) == (5, "")
    assert r.buy_quantity(5, 100.0, 0, 0, 10_000) == (2, "order size")        # $200 cap
    assert r.buy_quantity(5, 100.0, 14_950, 0, 300_000)[1] == "concentration"  # $15k cap
    assert r.buy_quantity(5, 100.0, 0, 59_900, 300_000)[1] == "gross exposure"  # $60k cap


def test_stop_hit():
    r = RiskLimits()
    assert r.stop_hit(98.5, 100.0)
    assert not r.stop_hit(98.6, 100.0)
    assert not r.stop_hit(None, 100.0)


# ── pre-open and start-up ───────────────────────────────────────────────────

def test_no_orders_during_preopen():
    t, m, p, _ = make({"AAA": flat()})
    t.on_event("SESSION_PREOPEN", "pre-open", {})
    assert t.on_tick(m, p) is None
    t.on_event("AUCTION_RESULT", "opening cross", {})
    assert t.on_tick(m, p) is not None


def test_only_the_starter_trades_before_real_portfolio_state():
    # Before the first fill the exchange has not sent the portfolio, so the
    # local copy is the placeholder: the starter may go, the signal may not.
    placeholder = FakePortfolio(cash=100_000.0, positions={}, net_worth=100_000.0)
    t, m, _, c = make({"AAA": flat(), "UP": trend()})
    s = t.on_tick(m, placeholder)
    assert (s.symbol, s.side, s.quantity) == ("AAA", "buy", 5)
    t.on_fill("buy", s.symbol, s.quantity, s.price)
    c.t += 1
    assert t.on_tick(m, placeholder) is None          # no crossover on placeholder
    assert t._start_net_worth is None
    real = FakePortfolio(positions={"AAA": 5})
    assert t.on_tick(m, real).symbol == "UP"          # real state: signal trades
    assert t._start_net_worth == real.nw


# ── starter order ───────────────────────────────────────────────────────────

def test_starter_is_small_marketable_buy():
    t, m, p, _ = make({"BBB": flat(), "AAA": flat()})
    s = t.on_tick(m, p)
    assert (s.symbol, s.side, s.quantity, s.price) == ("AAA", "buy", 5, m.best_ask("AAA"))


def test_starter_latches_on_fill_not_on_send():
    t, m, p, c = make({"AAA": flat(), "BBB": flat()})
    first = t.on_tick(m, p)
    c.t += 1
    assert t.on_tick(m, p) is None                    # waiting, no duplicate
    c.t += STARTER_RETRY_SEC
    retry = t.on_tick(m, p)
    assert retry is not None and retry.side == "buy"  # re-sent: never filled
    t.on_fill("buy", retry.symbol, retry.quantity, retry.price)
    c.t += STARTER_RETRY_SEC
    assert t.on_tick(m, p) is None                    # filled: starter done
    assert first.quantity == retry.quantity == 5


def test_starter_gives_up_after_max_attempts():
    t, m, p, c = make({"AAA": flat()})
    sent = 0
    for _ in range(STARTER_MAX_ATTEMPTS + 2):
        if t.on_tick(m, p) is not None:
            sent += 1
        c.t += STARTER_RETRY_SEC
    assert sent == STARTER_MAX_ATTEMPTS


# ── crossover signal ────────────────────────────────────────────────────────

def test_flat_tape_sits_out():
    t, m, p, _ = filled_trader({"AAA": flat()})
    assert t.on_tick(m, p) is None


def test_uptrend_rests_a_bid_at_the_touch():
    # A maker: the buy joins the bid instead of paying the taker fee.
    t, m, p, _ = filled_trader({"AAA": flat(), "UP": trend()})
    s = t.on_tick(m, p)
    assert (s.symbol, s.side) == ("UP", "buy")
    assert m.best_bid("UP") - 0.01 < s.price <= m.best_bid("UP")   # to the cent, down


def test_downtrend_sells_only_shares_held():
    t, m, p, _ = filled_trader({"AAA": flat(), "DN": trend(step=-0.001)},
                               FakePortfolio(positions={"DN": 3}))
    s = t.on_tick(m, p)
    assert (s.symbol, s.side, s.quantity) == ("DN", "sell", 3)
    t2, m2, p2, _ = filled_trader({"AAA": flat(), "DN": trend(step=-0.001)},
                                  FakePortfolio(positions={"ZZZ": 6}))
    assert t2.on_tick(m2, p2) is None                 # nothing held: long-only


def test_one_resting_quote_per_symbol_until_the_touch_moves():
    t, m, p, c = filled_trader({"AAA": flat(), "UP": trend()})
    s = t.on_tick(m, p)
    t.on_ack("id-1", s.symbol, s.side, s.price)
    c.t += 1
    assert t.on_tick(m, p) is None                    # the bid is still resting
    assert t.take_cancels() == []
    m.books["UP"] = trend(px=100.0 * (1 + 2 * QUOTE_DRIFT))   # market ran away
    c.t += 1
    assert t.on_tick(m, p) is None
    assert t.take_cancels() == [("id-1", "UP")]       # pulled, to re-join higher
    c.t += 1                                          # cancel grace has passed
    again = t.on_tick(m, p)
    assert (again.symbol, again.side) == ("UP", "buy")
    assert again.price > s.price


# ── risk limits inside the trader ───────────────────────────────────────────

def test_concentration_blocks_buy():
    # 160 shares bought at ~$104.6 is ~$16.7k, above 5% of $300k. Bought at
    # today's price, so no profit exit is due and the trend still says buy.
    t, m, p, c = filled_trader({"AAA": flat(), "UP": trend()},
                               FakePortfolio(positions={"UP": 160}))
    t.on_fill("buy", "UP", 160, 104.6)
    assert t.on_tick(m, p) is None
    assert t._quote("UP", "buy", 5, c.t, "test", p.nw) is None   # the limit, by itself


def test_a_starting_grant_does_not_count_toward_the_limits():
    # The same $70k, granted by the venue at the open rather than bought:
    # the limits measure what the seat traded, so the starter still buys.
    t, m, p, c = make({"AAA": flat(), "BIG": flat(px=1_000.0), "UP": trend()},
                      FakePortfolio(positions={"BIG": 70}))
    s = t.on_tick(m, p)
    assert s.side == "buy"


def test_gross_exposure_blocks_buy():
    # $70k bought is above 20% of $300k: the crossover buy on UP is blocked.
    t, m, p, c = filled_trader({"AAA": flat(), "BIG": flat(px=1_000.0), "UP": trend()},
                               FakePortfolio(positions={"BIG": 70}))
    t.on_fill("buy", "BIG", 70, 1_000.0)
    assert t.on_tick(m, p) is None


def test_starter_sells_held_shares_when_halted():
    p = FakePortfolio(positions={"AAA": 6})
    t, m, _, _ = make({"AAA": flat()}, p)
    t._start_net_worth = p.nw / 0.98                   # already down 2%
    s = t.on_tick(m, p)
    assert (s.symbol, s.side, s.quantity) == ("AAA", "sell", 5)


def test_session_loss_limit_stops_buys_but_allows_sells():
    p = FakePortfolio(positions={"DN": 10})
    t, m, _, c = filled_trader({"AAA": flat(), "UP": trend(), "DN": trend(step=-0.001)}, p)
    p.nw *= 0.98                                      # down 2% since the open
    s = t.on_tick(m, p)
    assert (s.symbol, s.side) == ("DN", "sell")       # exit allowed, UP buy blocked
    c.t += 1
    assert t.on_tick(m, p) is None                    # UP still blocked


def test_stop_loss_sells_bought_shares():
    t, m, p, c = filled_trader({"AAA": flat()})
    p.positions["AAA"] = p.positions.get("AAA", 0) + 5
    m.books["AAA"] = flat(px=98.0)                    # bid 97.95, > 1.5% below ~100.05
    s = t.on_tick(m, p)
    assert (s.symbol, s.side, s.quantity) == ("AAA", "sell", 5)


@pytest.mark.parametrize("held", [0, 2, 5, 9])
def test_sell_never_exceeds_holdings(held):
    t, m, p, _ = filled_trader({"AAA": flat(), "DN": trend(step=-0.002)},
                               FakePortfolio(positions={"DN": held, "ZZZ": 6}))
    s = t.on_tick(m, p)
    if held == 0:
        assert s is None
    else:
        assert s.side == "sell" and s.quantity == min(5, held)


# ── profit booking for crossover positions ──────────────────────────────────

def own(books, symbol, qty, entry):
    """A trader carrying `qty` shares of `symbol` it traded at `entry`
    (negative for a short), at a 6 bp taker fee: buffer 0.3%, so take profit
    at 0.6%, trail after 0.3% and give back at most 0.3%."""
    from team import momentum_trader as mt
    t, m, p, c = filled_trader({"AAA": flat(), **books},
                               FakePortfolio(positions={symbol: qty}))
    t.on_event("FEE_SCHEDULE", "fees", {"taker": 0.0006, "rebate": 0.0})
    t.on_fill("buy" if qty > 0 else "sell", symbol, abs(qty), entry)
    c.t += 2                                  # the venue's positions have caught up
    assert mt.TAKE_PROFIT_X == 2.0 and mt.TRAIL_X == 1.0
    return t, m, p, c


def test_take_profit_books_a_winner():
    t, m, p, c = own({"UP": trend()}, "UP", 10, 100.0)       # mid now ~104.5
    s = t.on_tick(m, p)
    assert (s.symbol, s.side, s.quantity) == ("UP", "sell", 10)
    assert s.price == round(m.best_ask("UP"), 2)             # maker, at the touch


def test_trailing_stop_locks_in_a_gain_that_is_fading():
    from team.momentum_trader import MAX_POSITION
    rise = trend(px=100.55 / 1.001 ** 44)                     # ends at mid 100.55
    t, m, p, c = own({"UP": rise}, "UP", MAX_POSITION, 100.0)  # at the cap: no adding
    first = t.on_tick(m, p)
    assert first is None or first.symbol != "UP"              # +0.5%: hold
    m.books["UP"] = rise + [100.24]                           # bid 100.19: 0.31% off 100.50
    c.t += 1
    s = t.on_tick(m, p)
    assert (s.symbol, s.side, s.quantity) == ("UP", "sell", MAX_POSITION)
    assert s.price == round(m.best_bid("UP"), 2)              # taker: protect the gain


def test_a_faded_trend_books_the_gain_without_waiting_for_a_reversal():
    t, m, p, c = own({"FLAT": flat(px=100.25)}, "FLAT", 10, 100.0)   # bid 100.20: +0.2%
    s = t.on_tick(m, p)
    assert (s.symbol, s.side) == ("FLAT", "sell")


def test_a_position_is_closed_after_the_holding_limit():
    from team.momentum_trader import MAX_HOLD_SEC, MAX_POSITION
    t, m, p, c = own({"UP": trend()}, "UP", MAX_POSITION, 104.6)   # trending, no gain yet
    first = t.on_tick(m, p)
    assert first is None or first.symbol != "UP"
    c.t += MAX_HOLD_SEC + 1
    s = t.on_tick(m, p)
    assert (s.symbol, s.side, s.quantity) == ("UP", "sell", MAX_POSITION)


def test_the_crossover_stops_adding_at_its_position_cap():
    from team.momentum_trader import MAX_POSITION
    t, m, p, c = own({"UP": trend()}, "UP", MAX_POSITION, 104.6)
    s = t.on_tick(m, p)
    assert s is None or s.symbol != "UP"


def test_a_short_takes_its_profit_by_buying_back():
    t, m, p, c = own({"DN": trend(step=-0.001)}, "DN", -10, 105.0)   # mid now ~95.7
    s = t.on_tick(m, p)
    assert (s.symbol, s.side, s.quantity) == ("DN", "buy", 10)

