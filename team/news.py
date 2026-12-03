"""
team/news.py — read a NEWS headline: buy, sell or leave it alone.

The finale venue sends headlines as session events:

    {"type": "session_event", "event": "NEWS", "message": ...,
     "data": {"symbol": "AAPL", "headline": ..., "source": ..., "tick": 4210,
              "id": "n-0137"}}

and the stock moves within about a minute. A seat passes when its net order
side on the stock between the headline and the move agrees with the
headline's direction for at least 65% of at least 20 headlines, and it
trades fewer than 40% of the headlines that carry no direction.

The model (scripts/train_news.py, models/news_v1.json) is TF-IDF on words
and on characters inside words, then a logistic regression, trained on the
1,000 practice headlines. In 5-fold cross-validation it called 99.7% of the
directional headlines it traded the right way and traded 1 of the 212
neutral ones; the course demo's word list called 91% right and traded 8.5%
of the neutral ones (results/finale/news_cv.json). The file holds plain numbers (vocabularies, idf weights,
coefficients), and HeadlineModel scores a headline with them in plain
Python, a few milliseconds each, so the bot does not need scikit-learn.
If the file is missing or unreadable, the word list is the fallback.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

MODEL_PATH = Path(__file__).resolve().parent.parent / "models" / "news_v1.json"

# The course demo's word list (week 8, d8_news_sentiment.py), the fallback.
POSITIVE = frozenset("""beat beats raise raises raised lifts lift boost boosts boosted gain gains
jump jumps surge surges rally rallies climb climbs record strong stronger robust solid
upgrade upgraded upgrades improve improves improving improved expansion expands growth
accelerates approval approves approved wins win won profit profitability doubles tops
exceeds exceed above higher favourable favorable upbeat rise rises rising recovers restores
buyback special dividend outperform confirmed secures""".split())
NEGATIVE = frozenset("""miss misses missed cut cuts cutting warn warns warning fall falls fell drop
drops slide slides plunge plunges tumble tumbles sink sinks lower lowers weak weaker weakens
decline declines loss losses wider downgrade downgraded downgrades investigation lawsuit
recall recalls fined abuse breach impairment junk delay delays halted disruption shortfall
short shrink shrinks slows slowing slashes suspend suspends withdraws block blocks collapse
collapses cancelled resigns doubts concerns cautious uncertainty burn defaults below layoffs
contracts lows low""".split())
NEGATORS = frozenset({"not", "no", "never", "without", "fewer", "despite"})

_WORD = re.compile(r"(?u)\b\w\w+\b")     # scikit-learn's default token pattern
_SPACES = re.compile(r"\s\s+")
DIRECTION = {"positive": 1, "negative": -1, "neutral": 0}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9% ]", " ", text.lower())).strip()


def lexicon_score(text: str) -> float:
    """(pos - neg) / (pos + neg + 1); a negator flips the next sentiment word."""
    pos = neg = 0
    flip = False
    for w in _norm(text).split():
        if w in NEGATORS:
            flip = True
            continue
        s = 1 if w in POSITIVE else (-1 if w in NEGATIVE else 0)
        if s:
            s = -s if flip else s
            pos, neg = pos + (s > 0), neg + (s < 0)
            flip = False
    return (pos - neg) / (pos + neg + 1)


def lexicon_label(text: str) -> str:
    score = lexicon_score(text)
    return "positive" if score > 0 else ("negative" if score < 0 else "neutral")


def _word_grams(text: str, lo: int, hi: int) -> list[str]:
    tokens = _WORD.findall(text.lower())
    grams = list(tokens) if lo == 1 else []
    for n in range(max(lo, 2), hi + 1):
        grams += [" ".join(tokens[i:i + n]) for i in range(len(tokens) - n + 1)]
    return grams


def _char_wb_grams(text: str, lo: int, hi: int) -> list[str]:
    """scikit-learn's char_wb analyzer: n-grams inside each space-padded word."""
    grams = []
    for w in _SPACES.sub(" ", text.lower()).split():
        w = f" {w} "
        for n in range(lo, hi + 1):
            offset = 0
            grams.append(w[offset:offset + n])
            while offset + n < len(w):
                offset += 1
                grams.append(w[offset:offset + n])
            if offset == 0:       # a word shorter than n is counted once
                break
    return grams


@dataclass(frozen=True)
class Reading:
    """What the seat acts on: +1 buy, -1 sell, 0 leave the stock alone."""
    direction: int
    label: str
    confidence: float
    model: str


class HeadlineModel:
    """models/news_v1.json, scored the way scikit-learn's pipeline scores it."""

    def __init__(self, blob: dict) -> None:
        self.version = blob.get("version", "news")
        self.classes = list(blob["classes"])
        self.threshold = float(blob.get("threshold", 0.5))
        self._parts = []
        offset = 0
        for v in blob["vectorizers"]:
            grams = _char_wb_grams if v["analyzer"] == "char_wb" else _word_grams
            lo, hi = v["ngram_range"]
            self._parts.append((grams, lo, hi, v["vocabulary"], v["idf"], offset))
            offset += len(v["idf"])
        # one row of coefficients per feature, one column per class
        self._coef = list(zip(*blob["coef"]))
        self._intercept = list(blob["intercept"])

    def probabilities(self, text: str) -> list[float]:
        z = list(self._intercept)
        for grams, lo, hi, vocab, idf, offset in self._parts:
            counts = Counter(i for g in grams(text, lo, hi) if (i := vocab.get(g)) is not None)
            if not counts:
                continue
            weights = {i: (1.0 + math.log(c)) * idf[i] for i, c in counts.items()}
            norm = math.sqrt(sum(w * w for w in weights.values()))
            for i, w in weights.items():
                row = self._coef[offset + i]
                for k in range(len(z)):
                    z[k] += row[k] * w / norm
        top = max(z)
        e = [math.exp(x - top) for x in z]
        total = sum(e)
        return [x / total for x in e]

    def classify(self, text: str) -> Reading:
        p = self.probabilities(text)
        k = max(range(len(p)), key=p.__getitem__)
        label = self.classes[k]
        if p[k] < self.threshold:
            label = "neutral"
        return Reading(DIRECTION.get(label, 0), label, p[k], self.version)


@lru_cache(maxsize=1)
def load_model(path: str = str(MODEL_PATH)) -> HeadlineModel | None:
    try:
        return HeadlineModel(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("NEWS   model %s unreadable (%s): the word list decides", path, exc)
        return None


def read_headline(text: str) -> Reading:
    """The model's call on a headline, or the word list's if there is no model."""
    model = load_model()
    if model is not None:
        try:
            return model.classify(text)
        except Exception:          # never let a headline stop the seat
            logger.exception("NEWS   model failed on %r: the word list decides", text)
    label = lexicon_label(text)
    return Reading(DIRECTION[label], label, abs(lexicon_score(text)), "lexicon")


def headline_of(message: str, data: dict) -> tuple[str | None, str]:
    """(symbol, headline) from a NEWS event; the message if data has no headline."""
    symbol = data.get("symbol") or None
    text = data.get("headline") or message or ""
    return (str(symbol) if symbol else None), str(text)
