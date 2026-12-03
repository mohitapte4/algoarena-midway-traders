"""The finale: headlines (team.news), the house desk's tells (team.desk),
the seats' orders on both, the broker standing aside, and the kill switch
riding out a venue that restarts."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from shared.messages import SessionEvent, TradeExecution
from team import news
from team.base_trader import (
    NEWS_CROSS, NEWS_HOLD_SEC, NEWS_QUIET_SEC, NEWS_SHARES, TELL_HOLD_SEC, TELL_SHARES,
)
from team.desk import DESK_ID, RULE, SAME_TICK_SEC, DeskWatch, predict
from team.risk import DROP_RESET_SEC, MAX_DROPS, KillSwitch
from team.venue import TeamBot
from tests.test_broker import handle, make as make_broker
from tests.test_momentum_trader import flat
from tests.test_rejects import ready

logging.disable(logging.CRITICAL)

NEGATIVE = "Tesla chief executive resigns abruptly amid probe"
POSITIVE = "AMD ends investigation overhang with clean audit"
NEUTRAL = "AMD opens new office in Austin"


def desk_print(symbol, qty, side, price=100.0):
    """A print with the house desk on `side` ("buy": it bought)."""
    return SimpleNamespace(symbol=symbol, quantity=qty, price=price,
                           buyer_id=DESK_ID if side == "buy" else "mm_aggressive",
                           seller_id=DESK_ID if side == "sell" else "mm_aggressive")


def seat(**books):
    t, m, p, c = ready(positions={"AAA": 20, "ZZZ": 6},
                       books={k: flat() for k in books} or {"AAA": flat()})
    return t, m, p, c


def tell(t, c, qty, side, symbol="AAA"):
    """A tell on the tape, then the next tick once it is confirmed."""
    t.on_tape(desk_print(symbol, qty, side))
    c.t += SAME_TICK_SEC + 0.05
    return t.on_tick(t._market, t._portfolio)


# ── the rule (team.desk) ────────────────────────────────────────────────────

def test_the_rule_has_a_call_for_every_tell_size():
    assert {q for q, _ in RULE} == set(range(1, 9))
    assert predict(3, +1, False) == +1          # size 3 after the other side: same way
    assert predict(4, -1, True) == +1           # size 4 after the same side: opposite
    assert predict(6, +1, False) == 0           # no block


def test_a_lone_small_desk_print_is_a_tell_once_its_tick_is_over():
    w = DeskWatch()
    w.on_print("AAA", 3, DESK_ID, "mm", 100.0, 10.0)
    assert w.due(10.1) == []                     # its tick may not be over
    [t] = w.due(10.0 + SAME_TICK_SEC)
    assert (t.symbol, t.side, t.qty, t.repeat, t.direction) == ("AAA", 1, 3, False, 1)
    assert t.tradeable and t.order_side == "buy"


def test_a_large_print_split_between_two_counterparties_is_not_a_tell():
    w = DeskWatch()
    w.on_print("AAA", 5, DESK_ID, "mm_passive", 100.0, 10.0)
    w.on_print("AAA", 15, DESK_ID, "mm_aggressive", 100.0, 10.01)
    assert w.due(12.0) == []


def test_a_small_print_inside_the_desks_own_flow_is_not_a_tell():
    w = DeskWatch()
    w.on_print("AAA", 15, "mm", DESK_ID, 100.0, 0.0)        # a block print
    w.on_print("AAA", 3, "mm", DESK_ID, 100.0, 2.0)         # its tail, 2 ticks on
    assert w.due(3.0) == []
    w.on_print("AAA", 3, "mm", DESK_ID, 100.0, 6.0)         # 4 ticks of quiet
    assert len(w.due(7.0)) == 1


def test_the_call_turns_on_the_previous_tells_side():
    w = DeskWatch()
    w.on_print("AAA", 1, DESK_ID, "mm", 100.0, 0.0)
    w.on_print("AAA", 1, DESK_ID, "mm", 100.0, 10.0)
    w.on_print("AAA", 1, "mm", DESK_ID, 100.0, 20.0)
    calls = [(t.repeat, t.direction) for t in w.due(30.0)]
    # first tell: no previous one (counts as the other side); then the same
    # side twice; then a sell after a buy
    assert calls == [(False, -1), (True, 1), (False, 1)]


def test_prints_without_the_desk_are_ignored():
    w = DeskWatch()
    assert w.on_print("AAA", 3, "mm_a", "mm_b", 100.0, 0.0) is None
    assert w.due(5.0) == []


# ── the seats on a tell ─────────────────────────────────────────────────────

def test_a_tell_rests_an_order_at_the_touch_on_the_blocks_side():
    t, m, p, c = seat()
    s = tell(t, c, 3, "buy")
    assert (s.side, s.quantity, s.price) == ("buy", TELL_SHARES, m.best_bid("AAA"))
    assert t.orders.live("AAA", "buy").purpose == "tell"


def test_a_tell_with_its_side_of_the_book_empty_rests_at_the_mark():
    t, m, p, c = seat()
    m.best_bid = lambda s: None                 # no bids in the name for now
    t.marks["AAA"] = 100.0
    s = tell(t, c, 3, "buy")
    assert (s.side, s.price) == ("buy", 100.0)
    assert t.orders.live("AAA", "buy").purpose == "tell"


def test_the_mark_never_crosses_the_other_side_of_the_book():
    t, m, p, c = seat()
    m.best_bid = lambda s: None
    t.marks["AAA"] = 101.0                      # above the ask (100.05)
    s = tell(t, c, 3, "buy")
    assert s.price == pytest.approx(m.best_ask("AAA") - 0.01)


def test_a_tell_whose_block_goes_the_other_way_sells_from_the_shares_held():
    t, m, p, c = seat()
    s = tell(t, c, 5, "buy")                    # size 5, first tell: opposite
    assert (s.side, s.price) == ("sell", m.best_ask("AAA"))


def test_sizes_not_traded_and_tells_with_no_block_send_nothing_but_quiet_the_name():
    t, m, p, c = seat()
    assert tell(t, c, 1, "buy") is None          # 74% on the history: not traded
    assert t._in_window("AAA", c.t)
    assert t._place("AAA", "buy", 5, 99.0, c.t, "test", taker=False,
                    purpose="quote") is None
    c.t += TELL_HOLD_SEC
    assert tell(t, c, 4, "sell") is None         # size 4 after the other side: no block
    assert t.finale_counts["tells"] == 2 and not t.finale_counts["tells traded"]


def test_the_tell_order_is_cancelled_after_its_hold():
    t, m, p, c = seat()
    s = tell(t, c, 3, "buy")
    t.on_ack("o1", "AAA", "buy", s.price)
    c.t += TELL_HOLD_SEC
    t.on_tick(m, p)
    assert ("o1", "AAA") in t.take_cancels()


def test_a_filled_tell_order_is_offered_back_once_the_name_is_quiet():
    t, m, p, c = seat()
    s = tell(t, c, 3, "buy")
    t.on_fill("buy", "AAA", s.quantity, s.price)
    p.positions["AAA"] += s.quantity
    c.t += TELL_HOLD_SEC + 1
    back = t.on_tick(m, p)                       # the trade is closed, the exit sent
    assert (back.side, back.quantity, back.price) == ("sell", TELL_SHARES, m.best_ask("AAA"))
    assert t.orders.live("AAA", "sell").purpose == "tell exit"


def test_a_venue_that_charges_makers_gets_one_share_a_tell():
    t, m, p, c = seat()
    t.rebate = -0.01
    assert tell(t, c, 3, "buy").quantity == 1


def test_a_routed_seat_trades_the_tells_on_its_own_venue():
    from team.base_trader import RoutedSeat
    t, m, p, c = seat()
    r = RoutedSeat(clock=c)
    r._shorts_allowed = False
    r.on_tick(m, p)
    s = tell(r, c, 6, "sell")                    # size 6 after the other side: no block
    assert s is None
    c.t += TELL_HOLD_SEC
    s = tell(r, c, 6, "sell")                    # now after the same side: same way
    assert (s.side, s.price) == ("sell", m.best_ask("AAA"))


# ── headlines (team.news) ───────────────────────────────────────────────────

def test_the_saved_model_reads_headlines_both_ways_and_leaves_neutral_ones():
    assert news.load_model() is not None
    assert news.read_headline(NEGATIVE).direction == -1
    assert news.read_headline(POSITIVE).direction == 1
    assert news.read_headline(NEUTRAL).direction == 0
    p = news.load_model().probabilities(POSITIVE)
    assert sum(p) == pytest.approx(1.0)


def test_without_the_model_the_word_list_decides(monkeypatch):
    monkeypatch.setattr(news, "load_model", lambda *a: None)
    r = news.read_headline("Nvidia warns of weaker demand, cuts forecast")
    assert (r.direction, r.model) == (-1, "lexicon")
    assert news.load_model.__name__ == "<lambda>"


def test_the_headline_comes_from_the_events_data_or_its_message():
    assert news.headline_of("msg", {"symbol": "AMD", "headline": POSITIVE}) == ("AMD", POSITIVE)
    assert news.headline_of(POSITIVE, {"symbol": "AMD"}) == ("AMD", POSITIVE)
    assert news.headline_of("msg", {}) == (None, "msg")


def headline(t, symbol, text):
    t.on_event("NEWS", text, {"symbol": symbol, "headline": text, "source": "ArenaWire",
                              "tick": 4210, "id": "n-0137"})


def test_a_directional_headline_is_taken_at_once_on_a_cheap_venue():
    t, m, p, c = seat(AMD=1)
    t.taker = 0.001
    headline(t, "AMD", POSITIVE)
    s = t.news_signal()
    assert (s.side, s.quantity) == ("buy", NEWS_SHARES)
    assert s.price == pytest.approx(m.best_ask("AMD") * (1 + NEWS_CROSS), abs=0.01)
    order = t.orders.live("AMD", "buy")
    assert order.purpose == "news entry" and order.taker
    assert t.news_signal() is None               # one entry per headline


def test_a_headline_on_a_dear_venue_rests_at_the_touch():
    t, m, p, c = seat(AMD=1)
    t.taker = 0.004
    headline(t, "AMD", POSITIVE)
    s = t.news_signal()
    assert s.side == "buy" and s.price == m.best_bid("AMD") and s.quantity < NEWS_SHARES
    assert not t.orders.live("AMD", "buy").taker


def test_a_resting_headline_order_with_no_bids_stays_below_the_ask():
    t, m, p, c = seat(AMD=1)
    t.taker = 0.004
    m.best_bid = lambda s: None
    t.marks["AMD"] = 105.0                      # a stale mark above the ask
    headline(t, "AMD", POSITIVE)
    s = t.news_signal()
    assert s.price == pytest.approx(m.best_ask("AMD") - 0.01)
    assert not t.orders.live("AMD", "buy").taker


def test_a_routed_seat_trades_a_headline_on_the_house_at_one_share():
    from team.base_trader import RoutedSeat
    t, m, p, c = seat(AMD=1)
    r = RoutedSeat(clock=c)
    r.on_tick(m, p)
    r.taker, r.rebate = 0.04, -0.01             # the house: makers pay 100 bp
    headline(r, "AMD", NEGATIVE.replace("Tesla", "AMD"))
    s = r.news_signal()
    assert (s.side, s.quantity, s.price) == ("sell", 1, m.best_ask("AMD"))
    assert not r.orders.live("AMD", "sell").taker


def test_a_neutral_headline_sends_nothing_and_quiets_the_name():
    t, m, p, c = seat(AMD=1)
    headline(t, "AMD", NEUTRAL)
    assert t.news_signal() is None
    assert t._in_window("AMD", c.t)
    assert t._place("AMD", "buy", 5, 99.0, c.t, "test", taker=False,
                    purpose="quote") is None
    c.t += NEWS_QUIET_SEC + 1
    assert not t._in_window("AMD", c.t)


def test_a_negative_headline_sells_and_the_position_is_closed_after_the_move():
    t, m, p, c = seat(TSLA=1)
    p.positions["TSLA"] = 20
    t._sync_ledger(p, c.t + 5)
    t.taker = 0.001
    headline(t, "TSLA", NEGATIVE)
    s = t.news_signal()
    assert s.side == "sell"
    t.on_fill("sell", "TSLA", s.quantity, s.price)
    p.positions["TSLA"] -= s.quantity
    c.t += NEWS_HOLD_SEC
    back = t.on_tick(m, p)
    assert (back.side, back.quantity) == ("buy", s.quantity)
    assert t.orders.live("TSLA", "buy").purpose == "news exit"


def test_the_bot_sends_the_headline_order_the_moment_the_event_arrives(monkeypatch):
    import trader.config as cfg
    monkeypatch.setattr(cfg, "TEAM_ID", "me")
    t, m, p, c = seat(AMD=1)
    t.taker = 0.001
    bot = TeamBot(t)
    sent = []

    async def place(signal):
        sent.append(signal)

    bot._place_order = place
    asyncio.run(bot._on_session_event(SessionEvent(
        event="NEWS", message=POSITIVE,
        data={"symbol": "AMD", "headline": POSITIVE, "source": "ArenaWire",
              "tick": 4210, "id": "n-0137"})))
    assert [(s.symbol, s.side) for s in sent] == [("AMD", "buy")]


def test_the_bot_hands_every_print_to_the_desk_watch(monkeypatch):
    t, m, p, c = seat()
    bot = TeamBot(t)
    bot._handle(TradeExecution(trade_id="x", symbol="AAA", price=100.0, quantity=3,
                               buyer_id=DESK_ID, seller_id="mm", aggressor="buy",
                               fee=0.0).model_dump_json())
    assert t.desk.counts["candidates"] == 1


# ── the broker stands aside ─────────────────────────────────────────────────

def test_the_broker_stops_quoting_a_name_on_its_headline():
    b, sent, now = make_broker()
    handle(b, SessionEvent(event="NEWS", message=NEUTRAL,
                           data={"symbol": "AAPL", "headline": NEUTRAL}))
    assert b._paused("AAPL") and not b._paused("MSFT")
    now[0] += 91
    assert not b._paused("AAPL")


def test_the_broker_stops_quoting_a_name_on_a_desk_tell():
    b, sent, now = make_broker()

    async def go():
        b._on_trade(TradeExecution(trade_id="x", symbol="AAPL", price=100.0, quantity=3,
                                   buyer_id=DESK_ID, seller_id="mm", aggressor="buy",
                                   fee=0.0))
        await asyncio.sleep(0.1)
    asyncio.run(go())
    assert b._paused("AAPL") and not b._paused("MSFT")


# ── a venue that restarts does not end the block ────────────────────────────

def test_a_trip_on_dropped_connections_clears_once_the_links_hold(tmp_path):
    now = [0.0]
    k = KillSwitch("seat", lambda: now[0], kill_dir=tmp_path)
    for _ in range(MAX_DROPS):
        k.on_disconnect()
        now[0] += 1
    assert k.tripped
    now[0] += DROP_RESET_SEC - 10
    k.poll()
    assert k.tripped
    now[0] += 10
    k.poll()
    assert not k.tripped


def test_the_other_trips_never_clear(tmp_path):
    now = [0.0]
    k = KillSwitch("seat", lambda: now[0], kill_dir=tmp_path)
    k.trip("hard loss")
    now[0] += 10 * DROP_RESET_SEC
    k.poll()
    assert k.tripped


def test_a_tell_in_a_name_with_a_headline_playing_out_is_not_traded():
    # a tell order there would count as trading the headline, even a neutral one
    t, m, p, c = seat(AMD=1)
    headline(t, "AMD", NEUTRAL)
    assert tell(t, c, 3, "buy", symbol="AMD") is None
    c.t += NEWS_QUIET_SEC + 1
    assert tell(t, c, 3, "sell", symbol="AMD") is not None


def test_the_name_goes_quiet_on_the_desk_print_before_the_tell_is_confirmed():
    t, m, p, c = seat()
    t.on_tape(desk_print("AAA", 3, "buy"))
    assert t._place("AAA", "buy", 2, 99.0, c.t, "link", taker=False,
                    purpose="link", second=True) is None
