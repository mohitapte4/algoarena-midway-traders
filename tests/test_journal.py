"""Phase 4: the structured session journal (team.journal)."""

from __future__ import annotations

import asyncio
import json
import logging

from team.journal import NULL_JOURNAL, STATE_EVERY_SEC, Journal, read
from tests.test_broker import make as make_broker
from tests.test_momentum_trader import FakePortfolio, filled_trader, flat, make, trend

logging.disable(logging.CRITICAL)


def lines(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def test_every_line_is_a_json_object_with_the_common_fields(tmp_path):
    j = Journal(tmp_path / "seat.jsonl", "seat_1")
    j.write("order", venue="home", symbol="AAA", price=float("nan"), why={"z": 1.23456789})
    j.close()
    start, order = lines(tmp_path / "seat.jsonl")
    assert start["kind"] == "start" and start["schema"] == 1
    assert set(order) >= {"ts", "seat", "venue", "kind"}
    assert order["seat"] == "seat_1" and order["price"] is None     # NaN -> null
    assert order["why"]["z"] == 1.23457                             # 6 significant places
    assert "T" in order["ts"] and order["ts"][-6] in "+-"           # ISO time with offset


def test_the_null_journal_writes_nothing():
    assert not NULL_JOURNAL.enabled
    NULL_JOURNAL.write("order", symbol="AAA")                       # no file, no error


def test_a_torn_last_line_is_skipped(tmp_path):
    path = tmp_path / "x.jsonl"
    path.write_text('{"kind": "state"}\n{"kind": "ord', encoding="utf-8")
    assert read(path) == [{"kind": "state"}]


def test_a_seat_journals_its_orders_fills_and_state(tmp_path):
    t, m, p, c = make({"AAA": flat(), "UP": trend()})
    t.journal = Journal(tmp_path / "t1.jsonl", "trader_1")
    starter = t.on_tick(m, p)
    t.on_fill("buy", starter.symbol, starter.quantity, starter.price)
    c.t += 1
    t.on_tick(m, FakePortfolio(positions={"AAA": 5}))                # the crossover in UP
    c.t += STATE_EVERY_SEC + 1
    t.on_tick(m, FakePortfolio(positions={"AAA": 5}))
    recs = lines(tmp_path / "t1.jsonl")
    kinds = [r["kind"] for r in recs]
    assert {"order", "fill", "state"} <= set(kinds)
    first = next(r for r in recs if r["kind"] == "order")
    assert first["symbol"] == "AAA" and "starter" in first["reason"]
    assert {"halted", "kill", "rejects", "position"} <= set(first["risk"])
    up = next(r for r in recs if r["kind"] == "order" and r["symbol"] == "UP")
    assert {"short_ma", "long_ma", "gap", "buffer"} <= set(up["signal"])
    fill = next(r for r in recs if r["kind"] == "fill")
    assert fill["position"] == 5 and fill["purpose"].startswith("starter")
    state = next(r for r in recs if r["kind"] == "state")
    assert {"net_worth", "pnl", "positions", "open_orders", "risk", "tick_us"} <= set(state)


def test_state_lines_come_at_most_every_ten_seconds(tmp_path):
    t, m, p, c = filled_trader({"AAA": flat()})
    t.journal = Journal(tmp_path / "t.jsonl", "trader_1")
    for _ in range(30):                                              # 3 s of 0.1 s ticks
        c.t += 0.1
        t.on_tick(m, p)
    assert sum(r["kind"] == "state" for r in lines(tmp_path / "t.jsonl")) == 1


def test_the_broker_journals_each_requote(tmp_path):
    b, sent, _ = make_broker(positions={"AAPL": 25})
    b._owner.journal = Journal(tmp_path / "b.jsonl", "broker")
    asyncio.run(b.quote_symbol("AAPL"))
    quote = next(r for r in lines(tmp_path / "b.jsonl") if r["kind"] == "quote")
    assert quote["symbol"] == "AAPL" and quote["bid"] < quote["ask"]
    assert {"bid_qty", "ask_qty", "centre", "width", "skew", "inventory"} <= set(quote)


def test_an_ipo_indication_is_journaled(tmp_path):
    t, m, p, c = filled_trader({"AAA": flat()})
    t.journal = Journal(tmp_path / "t.jsonl", "trader_1")
    assert t.on_ipo("LUNA", 45.0, 52.0, 3000, {}) == (200, 52.0)
    bid = next(r for r in lines(tmp_path / "t.jsonl") if r["kind"] == "ipo_bid")
    assert (bid["symbol"], bid["qty"], bid["max_price"]) == ("LUNA", 200, 52.0)
