"""
team/desk.py — the house desk's tells, and which way its next block goes.

Every finale venue runs a house execution desk (buyer_id or seller_id
"house_desk"). Now and then it sends a small marketable order, a tell; some
tells announce that the desk will work a large order a few ticks later in
the tell's direction, some the opposite, and some nothing. The finale scores
the direction of a seat's net orders in the few ticks after each tell
against that hidden rule: at least 50 scored tells, at least 65% right.

What the week 9 history (200 sessions, 1.8M prints) shows:

  * A tell is a single desk print of 8 shares or fewer, with no other desk
    print in the name in the 3 ticks before it.
  * When a tell announces a block, the block starts exactly 3 ticks later:
    one print a tick at a constant size (12-20 shares) for about 5 ticks,
    then the desk works back to flat the other way at mixed sizes.
  * Which way the block goes depends on the tell's size and on whether the
    previous tell in the same name was on the same side (a first tell counts
    as "not the same side"). RULE below is that table. Nothing else we
    tried adds to it: momentum, the book, the desk's inventory, time, price
    digits, a gradient-boosted model on 12 features.

Tested by session (scripts/desk_tells.py), the rule calls 78% of the blocks
the right way (per session: 71% to 84%). On sizes 3-6, the sizes we trade,
it is 85%, and when it says no block follows, none does 85% of the time.
Sizes 1, 2, 7 and 8 are 74%, so they are not traded.

DeskWatch takes every print. A candidate tell is confirmed SAME_TICK_SEC
later, once no other desk print in the name has arrived in the same tick: a
large print split between two counterparties (15 + 5) is not a tell.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

DESK_ID = "house_desk"
TELL_MAX_QTY = 8
QUIET_BEFORE_SEC = 3.5      # no desk print in the name for 3 ticks (1 s each) before
SAME_TICK_SEC = 0.25        # prints this close together came in the same tick

# (tell size, previous tell in the name on the same side?) -> where the block
# goes: +1 the tell's side, -1 the other side, 0 no block.
RULE: dict[tuple[int, bool], int] = {
    (1, True): +1, (1, False): -1,
    (2, True): -1, (2, False): +1,
    (3, True): 0, (3, False): +1,
    (4, True): -1, (4, False): 0,
    (5, True): 0, (5, False): -1,
    (6, True): +1, (6, False): 0,
    (7, True): -1, (7, False): +1,
    (8, True): +1, (8, False): -1,
}
TRADE_SIZES = frozenset({3, 4, 5, 6})   # 85% right on the history; 1, 2, 7, 8: 74%


@dataclass
class Tell:
    symbol: str
    side: int            # +1 the desk bought, -1 it sold
    qty: int
    price: float
    t0: float
    repeat: bool = False     # the previous tell in the name was on the same side
    direction: int = 0       # where the block goes: +1 buy, -1 sell, 0 none

    @property
    def tradeable(self) -> bool:
        return self.direction != 0 and self.qty in TRADE_SIZES

    @property
    def order_side(self) -> str | None:
        return {1: "buy", -1: "sell"}.get(self.direction)


def predict(qty: int, side: int, repeat: bool) -> int:
    """The block's direction (+1 buy, -1 sell, 0 none) for a tell."""
    return side * RULE.get((qty, repeat), 0)


class DeskWatch:
    """Finds the desk's tells in the prints and calls their direction."""

    def __init__(self) -> None:
        self._last_print: dict[str, float] = {}     # symbol -> last desk print
        self._last_side: dict[str, int] = {}        # symbol -> last tell's side
        self._pending: dict[str, Tell] = {}
        self._ready: list[Tell] = []
        self.counts = {"prints": 0, "candidates": 0, "split": 0, "tells": 0}

    def on_print(self, symbol: str, qty: int, buyer: str, seller: str,
                 price: float, now: float) -> Tell | None:
        """Every print on the venue. Returns a candidate tell, with its call
        made on what is known now, or None. It is confirmed by due()."""
        if buyer == DESK_ID:
            side = 1
        elif seller == DESK_ID:
            side = -1
        else:
            return None
        self._confirm(now)
        self.counts["prints"] += 1
        last = self._last_print.get(symbol, -math.inf)
        self._last_print[symbol] = now
        pending = self._pending.get(symbol)
        if pending is not None:
            # another desk print in the same tick: part of a larger order
            del self._pending[symbol]
            self.counts["split"] += 1
            return None
        if qty > TELL_MAX_QTY or now - last < QUIET_BEFORE_SEC:
            return None
        repeat = self._last_side.get(symbol) == side
        tell = Tell(symbol, side, int(qty), float(price), now, repeat,
                    predict(int(qty), side, repeat))
        self._pending[symbol] = tell
        self.counts["candidates"] += 1
        return tell

    def due(self, now: float) -> list[Tell]:
        """Tells confirmed since the last call, oldest first."""
        self._confirm(now)
        out, self._ready = self._ready, []
        return out

    def _confirm(self, now: float) -> None:
        for symbol, tell in list(self._pending.items()):
            if now - tell.t0 >= SAME_TICK_SEC:
                del self._pending[symbol]
                # the call is remade here: an earlier tell in the name may
                # have been confirmed after this one arrived
                tell.repeat = self._last_side.get(symbol) == tell.side
                tell.direction = predict(tell.qty, tell.side, tell.repeat)
                self._last_side[symbol] = tell.side
                self.counts["tells"] += 1
                self._ready.append(tell)
