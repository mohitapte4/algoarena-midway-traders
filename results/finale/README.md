# Finale evidence

Every finale number in `POSTMORTEM.md` comes from one of the files here, and
each file is rebuilt by one script in `scripts/`. All of them share the block in
`scripts/finale_window.py`: 13:10:30 to 16:00 CT on Dec 3, from just after the
open to just before the team venues reopen at 16:00:26.

## Inputs

| Input | Where it is |
|---|---|
| Our seats' journals, `logs/midway_traders_*_20261203_*.jsonl` | in the repo |
| The course's recording of the Dec 3 house venue: `session_week10_20261203_190020_market.jsonl.gz` (pre-open) and `session_week10_20261203_191018_market.jsonl.gz` (13:10 to 14:26) | course download; put them in `sessions/` |
| The practice headlines, `finale_headlines_practice.csv` | course download; put it in `sessions/` |
| The week 9 history (`books/`, `trades/`) | course download (`week09_history.zip`); unzip to `../data/week09_history` |

`sessions/` is in `.gitignore`, so none of the course data is committed.

## Commands

From the repo root (on Windows, `PYTHONPATH="engine;."`):

```bash
export PYTHONPATH=engine:.
python scripts/finale_trading_pnl.py   . results/finale/finale_trading_pnl.json
python scripts/finale_by_purpose.py    . results/finale/finale_by_purpose.json
python scripts/finale_risk_score.py    . results/finale/finale_risk_score.json  sessions/session_week10_20261203_191018_market.jsonl.gz
python scripts/finale_journals.py      . results/finale/finale_journals.json    sessions/finale_headlines_practice.csv
python scripts/finale_tape_score.py    . results/finale/finale_tape_score.json  sessions/finale_headlines_practice.csv \
       sessions/session_week10_20261203_190020_market.jsonl.gz sessions/session_week10_20261203_191018_market.jsonl.gz
python scripts/desk_tells.py           ../data/week09_history                    # writes desk_tells.json
python scripts/desk_tell_baselines.py  . ../data/week09_history results/finale/desk_tell_baselines.json
python scripts/train_news.py           sessions/finale_headlines_practice.csv    # writes news_cv.json
```

The first two need only the journals. `train_news.py` also rewrites
`models/news_v1.json`, the model the seats load, so run it only to retrain.

## What each file holds

| File | Postmortem |
|---|---|
| `finale_trading_pnl.json` | §2: each seat's trading P&L over the block against holding its grant, by venue |
| `finale_by_purpose.json` | §2 and §3: the same P&L by order purpose; the purposes add up to the seat's total |
| `finale_risk_score.json` | §2: block change, return, max drawdown and `score_equity` for each seat |
| `finale_journals.json` | §3 and §5: uptime, futures orders, kill-switch trips, the 30 house headlines |
| `finale_tape_score.json` | §4: the tell rule and our scored moments on the recorded tape |
| `desk_tells.json`, `desk_tell_baselines.json` | §4: the rule and the w9_starter baselines on the held-out sessions |
| `news_cv.json` | §5: the headline model's cross-validation on the practice set |
