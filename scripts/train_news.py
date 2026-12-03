#!/usr/bin/env python
"""
scripts/train_news.py — train the finale headline model and save it as JSON.

    python scripts/train_news.py ../finale_headlines_practice.csv

The practice file has 1,000 headlines labelled positive / negative / neutral
(columns id, symbol, headline, source, tone). The model is TF-IDF on words
(1-2 grams) and on characters inside words (3-5 grams), then a logistic
regression. A headline whose top class has probability under THRESHOLD is
treated as neutral: the finale fails a seat that trades 40% or more of the
headlines with no direction, and pays only for the directional ones it gets
right.

The script reports 5-fold cross-validation (stratified, seed 0) for the
course demo's word lexicon and for the model, then fits the model on every
headline and writes models/news_v1.json: each vectorizer's vocabulary and
idf weights, the coefficients and the threshold. team/news.py scores a
headline from that file in plain Python, so the bot does not need
scikit-learn and does not depend on its version. The script checks that the
plain-Python scores match scikit-learn's on every headline before saving.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

import numpy as np
import pandas as pd
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import make_pipeline, make_union

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from team import news  # noqa: E402

THRESHOLD = 0.5
C = 10.0


def build():
    return make_pipeline(
        make_union(TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True),
                   TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), sublinear_tf=True)),
        LogisticRegression(C=C, max_iter=3000))


def scores(truth: np.ndarray, pred: np.ndarray) -> dict:
    directional = truth != "neutral"
    traded = pred != "neutral"
    return {"accuracy": float((truth == pred).mean()),
            "directional_traded": float(traded[directional].mean()),
            "directional_right": float((pred == truth)[directional & traded].mean()),
            "neutral_traded": float(traded[~directional].mean())}


def export(model, classes: list[str]) -> dict:
    union, lr = model.steps[0][1], model.steps[1][1]
    parts = []
    for name, vec in union.transformer_list:
        vocab = {term: int(i) for term, i in vec.vocabulary_.items()}
        parts.append({"name": name, "analyzer": vec.analyzer,
                      "ngram_range": list(vec.ngram_range), "vocabulary": vocab,
                      "idf": [float(x) for x in vec.idf_]})
    return {"version": "news_v1", "classes": classes,
            "vectorizers": parts,
            "coef": [[float(x) for x in row] for row in lr.coef_],
            "intercept": [float(x) for x in lr.intercept_],
            "threshold": THRESHOLD}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("csv")
    ap.add_argument("--out", default=str(ROOT / "models" / "news_v1.json"))
    ap.add_argument("--report", default=str(ROOT / "results" / "finale" / "news_cv.json"))
    args = ap.parse_args()
    data = pd.read_csv(args.csv)
    text, truth = data.headline.to_numpy(), data.tone.to_numpy()
    print(f"{len(data)} headlines: {data.tone.value_counts().to_dict()}")

    lex = np.array([news.lexicon_label(h) for h in text])
    oof = np.empty(len(data), dtype=object)
    conf = np.zeros(len(data))
    for train, test in StratifiedKFold(5, shuffle=True, random_state=0).split(text, truth):
        m = build().fit(text[train], truth[train])
        proba = m.predict_proba(text[test])
        oof[test] = m.classes_[proba.argmax(1)]
        conf[test] = proba.max(1)
    gated = np.where(conf < THRESHOLD, "neutral", oof)
    report = {"headlines": len(data), "folds": 5,
              "lexicon": scores(truth, lex),
              "model": scores(truth, oof.astype(str)),
              f"model, neutral below {THRESHOLD}": scores(truth, gated.astype(str))}
    for name, s in list(report.items())[2:]:
        print(f"  {name:28s} accuracy {s['accuracy']:.3f} | directional traded "
              f"{s['directional_traded']:.3f}, right {s['directional_right']:.3f} | "
              f"neutral traded {s['neutral_traded']:.3f}")

    model = build().fit(text, truth)
    classes = [str(c) for c in model.classes_]
    blob = export(model, classes)
    plain = news.HeadlineModel(blob)
    ours = np.array([plain.probabilities(h) for h in text])
    theirs = model.predict_proba(text)
    gap = float(np.abs(ours - theirs).max())
    print(f"plain-Python scores vs scikit-learn: largest gap {gap:.2e}")
    if gap > 1e-6:
        print("the plain-Python scorer does not match; nothing saved")
        return 1
    t = time.perf_counter()
    for h in text[:200]:
        plain.classify(h)
    report["ms_per_headline"] = (time.perf_counter() - t) / 200 * 1000
    report["features"] = sum(len(v["idf"]) for v in blob["vectorizers"])
    print(f"{report['features']} features, {report['ms_per_headline']:.2f} ms a headline")

    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(blob, separators=(",", ":")), encoding="utf-8")
    rep = pathlib.Path(args.report)
    rep.parent.mkdir(parents=True, exist_ok=True)
    rep.write_text(json.dumps(report, indent=1), encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size / 1e6:.1f} MB) and {rep}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
