"""
Midway Traders — the HW 8 model seat: a trained classifier as the strategy.

The model (models/signal_v1.joblib, trained by homework/week8/train_walkforward.py)
reads the 16 features of team/ml_features.py and says whether the next minute's
mark move will be up, flat or down by more than a taker round trip. This seat
turns that into a target position per symbol: +QUANTITY on "up", -QUANTITY on
"down" (shorts only where the venue allows them), flat on "flat". It moves
toward the target with maker quotes through BaseTrader's order gate, so every
risk limit, the kill switch and the reject handling apply unchanged.

Model ops:
  * The artifact is loaded once, in __init__, never in on_tick.
  * Its metadata must list exactly team.ml_features.FEATURES, be readable, and
    be younger than MAX_AGE_DAYS. Otherwise the seat logs why and falls back to
    the momentum baseline from training (the sign of the 60-tick return, and
    only when it is larger than a taker round trip).
  * Features are updated once per venue tick (one sample per symbol per
    second, as in the history it was trained on), in O(1). A prediction is
    made every H ticks per symbol, the symbols staggered 6 ticks apart so at
    most one or two predict in the same second; the feature update plus
    predict_proba is timed and logged with the hot-path meters.
  * Drift: every prediction is scored H ticks later against the mark, and a
    rolling hit rate over the last DRIFT_WINDOW traded predictions is logged,
    with an alarm when it falls two standard errors below the out-of-sample
    hit rate recorded in the metadata.

Run (not one of the Friday seats):
    TEAM_ID=midway_traders_trader_1 python -m team.ml_trader
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import pathlib
import time
from collections import deque

# One thread for the model: a single-row gradient-boosting prediction takes
# about 3 ms on one thread and about 10 ms when OpenMP spins up its pool.
os.environ.setdefault("OMP_NUM_THREADS", "1")

from team.base_trader import BaseTrader, Signal, configure_logging
from team.hotpath import LatencyMeter
from team.ml_features import EQUITIES, FEATURES, SESSION_TICKS, SymbolFeatures, link_value
from team.rolling import Sampler

logger = logging.getLogger(__name__)

MODEL_PATH = pathlib.Path(__file__).resolve().parent.parent / "models" / "signal_v1.joblib"
MAX_AGE_DAYS = 30         # an older artifact is stale: retrain before trusting it
TICK_SEC = 1.0            # one feature row per symbol per venue tick
QUANTITY = 5              # shares per position
DRIFT_WINDOW = 200        # traded predictions in the rolling hit rate
DRIFT_MIN = 50            # no alarm on fewer than this
DEFAULT_H = 60            # used only when there is no metadata (fallback)
DEFAULT_COST = 0.0012     # likewise: the round-trip taker fee of the label
SIDES = (-1, 0, 1)        # class 0 down, 1 flat, 2 up


def load_artifact(path: pathlib.Path, today: dt.date) -> tuple[object | None, dict, str | None]:
    """(model, metadata, None) if the artifact is usable, else (None, meta, why)."""
    meta_path = path.with_suffix(".json")
    if not path.exists():
        return None, {}, f"no model at {path}"
    if not meta_path.exists():
        return None, {}, f"no metadata at {meta_path}"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, {}, f"unreadable metadata: {exc}"
    if meta.get("features") != FEATURES:
        return None, meta, "the model's feature list does not match team.ml_features"
    try:
        created = dt.datetime.fromisoformat(meta["created_utc"]).date()
    except (KeyError, ValueError):
        return None, meta, "metadata has no creation date"
    age = (today - created).days
    if age > MAX_AGE_DAYS:
        return None, meta, f"stale: trained {age} days ago (limit {MAX_AGE_DAYS})"
    try:
        import joblib
        model = joblib.load(path)
    except Exception as exc:                      # a broken pickle, a missing sklearn
        return None, meta, f"could not load the model: {exc!r}"
    if getattr(model, "n_features_in_", len(FEATURES)) != len(FEATURES):
        return None, meta, "the model expects a different number of features"
    return model, meta, None


class MLTrader(BaseTrader):
    """Target positions from the HW 8 classifier, with a momentum fallback."""

    MAX_SHORT = 50

    def __init__(self, model_path: pathlib.Path | str = MODEL_PATH, *,
                 today: dt.date | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.model, self.meta, self.fallback = load_artifact(
            pathlib.Path(model_path), today or dt.date.today())
        label = self.meta.get("label", {})
        self.horizon = int(label.get("horizon_ticks", DEFAULT_H))
        self.cost = float(label.get("round_trip", DEFAULT_COST))
        self.oos_hit = self.meta.get("oos_hit_rate")
        if self.model is not None:
            logger.info("MODEL  loaded %s v%s (%s), trained through %s, out-of-sample hit "
                        "rate %.3f", pathlib.Path(model_path).name, self.meta.get("version"),
                        self.meta.get("model"), self.meta.get("trained_through"),
                        self.oos_hit or float("nan"))
        else:
            logger.warning("MODEL  fallback to the momentum baseline: %s", self.fallback)
        self._feats: dict[str, SymbolFeatures] = {}
        self._tick_sampler = Sampler(TICK_SEC)
        self._ticks: dict[str, int] = {}
        self._volume: dict[str, float] = {}
        self._target: dict[str, int] = {}
        self._open_time: float | None = None
        self._pending: dict[str, deque[tuple[int, int, float]]] = {}   # per symbol
        self.hits: deque[int] = deque(maxlen=DRIFT_WINDOW)
        self.predict_time = LatencyMeter("features + predict")
        self.decisions = 0
        self._drift_alarm = False

    # ── market data ─────────────────────────────────────────────────────

    def on_event(self, event: str, message: str, data: dict) -> None:
        super().on_event(event, message, data)
        if event in ("AUCTION_RESULT", "SESSION_OPEN") and self._open_time is None:
            self._open_time = self._clock()

    def on_print(self, symbol: str, quantity: float) -> None:
        """Every print on the venue: the tick's traded volume."""
        self._volume[symbol] = self._volume.get(symbol, 0.0) + float(quantity)

    def on_snapshot(self, msg) -> None:
        """A book snapshot: at most one feature update per symbol per tick."""
        if msg.asset_type != "equity" or msg.ref_price <= 0 or msg.symbol in self.untradeable:
            return
        now = self._clock()
        if not self._tick_sampler.due(msg.symbol, now):
            return
        bid, bid_qty = (msg.bids[0][0], msg.bids[0][1]) if msg.bids else (0.0, 0.0)
        ask, ask_qty = (msg.asks[0][0], msg.asks[0][1]) if msg.asks else (0.0, 0.0)
        self.on_tick_row(msg.symbol, msg.ref_price, bid, bid_qty, ask, ask_qty, now)

    def on_tick_row(self, symbol: str, mark: float, bid: float, bid_qty: float,
                    ask: float, ask_qty: float, now: float) -> None:
        """One venue tick of one symbol (also the entry point for tests)."""
        start = time.perf_counter()
        st = self._feats.get(symbol)
        if st is None:
            st = self._feats[symbol] = SymbolFeatures()
        st.update(mark, bid, bid_qty, ask, ask_qty, self._volume.pop(symbol, 0.0))
        tick = self._ticks[symbol] = self._ticks.get(symbol, -1) + 1
        self._score(symbol, tick, mark)
        if (tick + self._offset(symbol)) % self.horizon == 0 and st.ready:
            self._decide(symbol, tick, now, mark, start)

    def _offset(self, symbol: str) -> int:
        """Stagger the symbols' decision ticks across the horizon: one
        gradient-boosting prediction takes about 10 ms, so ten in the same
        second would use the whole 0.1 s tick."""
        try:
            return EQUITIES.index(symbol) * (self.horizon // len(EQUITIES))
        except ValueError:
            return 0

    # ── the decision ────────────────────────────────────────────────────

    def _tod_tick(self, tick: int, now: float) -> int:
        """Ticks since the opening cross: the time-of-day feature."""
        if self._open_time is not None:
            return min(int(now - self._open_time), SESSION_TICKS)
        return min(tick, SESSION_TICKS)

    def _decide(self, symbol: str, tick: int, now: float, mark: float, start: float) -> None:
        x = self._feats[symbol].vector(self._tod_tick(tick, now),
                                       link_value(symbol, self._feats))
        if x is None:
            return
        if self.model is not None:
            import numpy as np
            proba = self.model.predict_proba(np.asarray([x], dtype=float))[0]
            side = SIDES[int(proba.argmax())]
            self.explain(symbol, p_down=float(proba[0]), p_flat=float(proba[1]),
                         p_up=float(proba[2]), model=self.meta.get("model"))
        else:
            ret_60 = x[FEATURES.index("ret_60")]
            side = (1 if ret_60 > 0 else -1) if abs(ret_60) > self.cost else 0
        self.predict_time.add(time.perf_counter() - start)
        self._target[symbol] = side * QUANTITY
        self.decisions += 1
        self._pending.setdefault(symbol, deque()).append((tick + self.horizon, side, mark))

    def _score(self, symbol: str, tick: int, mark: float) -> None:
        """Score predictions whose horizon has passed; watch the hit rate."""
        queue = self._pending.get(symbol)
        while queue and queue[0][0] <= tick:
            _, side, then = queue.popleft()
            if side != 0:
                self.hits.append(1 if side * (mark - then) > 0 else 0)
        if len(self.hits) >= DRIFT_MIN and self.oos_hit:
            n, rate = len(self.hits), self.hit_rate
            floor = self.oos_hit - 2 * math.sqrt(self.oos_hit * (1 - self.oos_hit) / n)
            alarm = rate < floor
            if alarm and not self._drift_alarm:
                logger.warning("DRIFT  rolling hit rate %.3f over %d predictions is below %.3f "
                               "(out-of-sample %.3f less two standard errors)",
                               rate, n, floor, self.oos_hit)
            self._drift_alarm = alarm

    @property
    def hit_rate(self) -> float:
        return sum(self.hits) / len(self.hits) if self.hits else float("nan")

    # ── the strategy hook ───────────────────────────────────────────────

    def _signal(self, market, portfolio, net_worth: float, now: float,
                halted: bool) -> Signal | None:
        """Move each symbol's own position toward the model's target."""
        for symbol in sorted(self._target):
            if self._in_window(symbol, now):
                continue
            target = self._target[symbol]
            held = self._bought.get(symbol, 0) - self._shorted.get(symbol, 0)
            if target > held and not halted:
                self._withdraw(symbol, "sell", now)
                signal = self._quote(symbol, "buy", target - held, now,
                                     f"model target {target:+d}, own position {held:+d}",
                                     net_worth)
            elif target < held:
                self._withdraw(symbol, "buy", now)
                qty = min(held - target, self.sellable(symbol, allow_short=target < 0))
                signal = (self._quote(symbol, "sell", qty, now,
                                      f"model target {target:+d}, own position {held:+d}",
                                      allow_short=target < 0) if qty >= 1 else None)
            else:
                self._withdraw(symbol, "buy", now)
                self._withdraw(symbol, "sell", now)
                signal = None
            if signal:
                return signal
        return None

    def session_summary(self) -> None:
        super().session_summary()
        logger.info("HOTPATH %s", self.predict_time.report())
        path = "model" if self.model is not None else f"fallback ({self.fallback})"
        logger.info("MODEL  %s: %d decisions; rolling hit rate %.3f over %d traded "
                    "predictions (out-of-sample %s)", path, self.decisions, self.hit_rate,
                    len(self.hits), f"{self.oos_hit:.3f}" if self.oos_hit else "n/a")


if __name__ == "__main__":
    log_path = configure_logging(os.environ.get("TEAM_ID", "trader"))
    logger.info("Logging to %s", log_path)
    MLTrader().run()
