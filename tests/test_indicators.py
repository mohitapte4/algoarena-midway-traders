"""The EMA trend filter (USE_EMA_FILTER, default OFF) and its indicator."""

import pytest

import team.momentum_trader as mt
from sim.session import SimSession
from team import config
from team.indicators import EMA
from team.momentum_trader import MomentumTrader
from team.sim_seat import SimSeat
from test_my_bot import Clock, FakeMarket, FakePortfolio, flat, trend, warmed


def test_first_value_is_the_first_price():
    assert EMA(span=3).update(10.0) == 10.0


def test_span3_matches_the_hand_computation():
    e = EMA(span=3)                       # alpha = 2 / (3 + 1) = 0.5
    got = [e.update(p) for p in (10.0, 11.0, 12.0)]
    assert got == pytest.approx([10.0, 10.5, 11.25])


def test_not_ready_until_span_prices():
    e = EMA(span=3)
    e.update(1.0)
    e.update(2.0)
    assert not e.ready
    e.update(3.0)
    assert e.ready


def test_flag_is_off_by_default(monkeypatch):
    monkeypatch.delenv("USE_EMA_FILTER", raising=False)
    assert config.env_flag("USE_EMA_FILTER") is False


def test_flag_off_never_touches_the_filter(monkeypatch):
    monkeypatch.setattr(config, "USE_EMA_FILTER", False)

    def boom(self, price):
        raise AssertionError("EMA used while the flag is off")
    monkeypatch.setattr(EMA, "update", boom)
    clock = Clock()
    seat = MomentumTrader(clock=clock)
    m, p = FakeMarket({"AAA": trend()}), FakePortfolio(positions={"AAA": 25})
    warmed(seat, clock, m, p)
    s = seat.on_tick(m, p)
    assert (s.side, s.symbol) == ("buy", "AAA")         # v1.0.0 behaviour


def test_flag_on_waits_for_a_warm_average(monkeypatch):
    monkeypatch.setattr(config, "USE_EMA_FILTER", True)
    clock = Clock()
    seat = MomentumTrader(clock=clock)
    m, p = FakeMarket({"AAA": trend()}), FakePortfolio(positions={"AAA": 25})
    warmed(seat, clock, m, p)
    assert seat.on_tick(m, p) is None                    # 2 samples of 120


@pytest.mark.parametrize("flag,warm_at,expected", [
    (False, 110.0, "buy"),     # off: the crossover alone decides
    (True, 110.0, None),       # on: the price is under its slow average
    (True, 95.0, "buy"),       # on, and the slow trend agrees
], ids=["off", "on-against-the-trend", "on-with-the-trend"])
def test_flag_on_blocks_only_a_crossover_against_the_trend(monkeypatch, flag, warm_at, expected):
    monkeypatch.setattr(config, "USE_EMA_FILTER", flag)
    monkeypatch.setattr(mt, "EMA_SPAN", 5)               # a short warm-up for the test
    clock = Clock()
    seat = MomentumTrader(clock=clock)
    m, p = FakeMarket({"AAA": flat(), "XYZ": flat(px=warm_at)}), FakePortfolio()
    warmed(seat, clock, m, p)                            # the starter takes AAA
    for _ in range(5):                                   # XYZ's average settles at warm_at
        seat.on_tick(m, p)
        clock.t += 1
    m.books["XYZ"] = trend()                             # 100 up to 104.6: the crossover says buy
    s = seat.on_tick(m, p)
    assert (s.side if s is not None and s.symbol == "XYZ" else None) == expected


def test_flag_on_runs_in_the_simulator(monkeypatch):
    monkeypatch.setattr(config, "USE_EMA_FILTER", True)
    bot = SimSeat()
    board = SimSession().run(n_ticks=400, seed=3, verbose=False, symbols=["NVDA"],
                             strategies=[("my_bot", bot)]).leaderboard
    assert next(r for r in board if r["team_id"] == "my_bot")["net_worth"] > 0
    assert bot.seat.ema["NVDA"].ready                    # fed once a tick, warm by tick 120


@pytest.mark.parametrize("raw,expected", [
    ("true", True), ("TRUE", True), ("1", True), ("yes", True), (" on ", True),
    ("false", False), ("0", False), ("", False),
])
def test_env_flag_accepts_the_usual_spellings(monkeypatch, raw, expected):
    monkeypatch.setenv("USE_EMA_FILTER", raw)
    assert config.env_flag("USE_EMA_FILTER") is expected
