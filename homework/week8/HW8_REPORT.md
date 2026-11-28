# HW 8: ML signals and model ops

Team: Midway Traders (2026Autumn 21), Mohit Parag Apte, Amy Wang, Akshay Shivdasani, Hoang Son Pham.

| File | What it is |
|---|---|
| `team/ml_features.py` | The 16 features, computed two ways: a whole session at once for training, and one tick at a time (O(1)) for the bot |
| `homework/week8/build_dataset.py` | Features and the fee-net label from the week-8 history |
| `homework/week8/train_walkforward.py` | Baselines, the model ladder, walk-forward metrics, leakage checks, the saved model |
| `homework/week8/backtest_oos.py` | The out-of-sample decisions run through our Week 4 backtester (`homework/week4/backtest_parquet.py`) |
| `homework/week8/test_hw8.py` | The look-ahead audit as tests |
| `models/signal_v1.joblib`, `models/signal_v1.json` | The fitted pipeline (scaler and model together) and its metadata |
| `team/ml_trader.py` | The trader that loads it, with the fallback and the drift monitor |
| `tests/test_ml_trader.py` | Feature parity, fallback and loading tests |
| `homework/week8/results/` | Every table and figure below, plus the run logs |

To rebuild, unzip the four week-8 history parts into one `week08_history` folder (it is not in the repo) and run, from `homework/week8`:

```bash
python build_dataset.py <week08_history>      # 22 s
python train_walkforward.py <week08_history>  # about 7 minutes
python backtest_oos.py <week08_history>       # 35 s
python -m pytest test_hw8.py -q               # 7 tests
```

From the repo root, `python -m pytest tests/test_ml_trader.py -q` runs the trader's tests. The timings come from an Intel Core i7-1355U laptop running Python 3.13.13, scikit-learn 1.9.0, pandas 2.3.3 and numpy 2.4.6. Seeds are fixed (7), so the metrics repeat exactly on a rerun.

## 1. Hypothesis, data and label

We wrote the hypothesis down before fitting anything: a stock's recent mark path, its book (spread, depth imbalance, microprice) and the last move of its week-8 leader predict the sign of the next 60 ticks of the mark well enough to beat always-up and the momentum rule out of sample. After that we check whether the prediction survives the taker fee and the spread.

The data is the week-8 history: 1,000 simulated sessions of 2,400 ticks (one tick is a second). Each row is one tick of one symbol, with the venue's mark and the top of the book. We use the ten equities. The ARENA10 index and the LUNA listing are left out, because LUNA doesn't exist for the whole session.

A decision is taken every 60 ticks from tick 120, when every window is full: 37 decisions per symbol per session, or 370,000 rows. The order reaches the venue one tick later, as in the Week 4 backtester, so the label is measured from t + 1.

With r = log(mark[t+1+60] / mark[t+1]) and a taker fee of 6 bp a side (3-sigma's venue, where trader_1 runs), the label is:

| Class | Rule | Share |
|---|---|---|
| up | r > 12 bp (a long pays the fee on both legs) | 29.8% |
| flat | \|r\| ≤ 12 bp (no trade pays for itself) | 40.2% |
| down | r < −12 bp | 30.0% |

A prediction of "up" goes long for the next 60 ticks, "down" goes short, and "flat" does nothing. The next decision comes 60 ticks later, so labels never overlap inside a session.

## 2. Features

All 16 are computed from rows at or before tick t (`team/ml_features.py`). The only negative shifts in the project are the two that build the label. The bot computes every feature in O(1) per tick: running sums for the windows (`team/rolling.py`), and recursive updates for the EMAs and Wilder's RSI.

| Feature | Definition at tick t | Rows used (`shift`) |
|---|---|---|
| `ret_1` | log(m_t / m_t−1) | `shift(0)`, `shift(1)` |
| `ret_10` | log(m_t / m_t−10) | `shift(10)` |
| `ret_60` | log(m_t / m_t−60) | `shift(60)` |
| `sma_gap` | m_t / mean(m_t−19 … m_t) − 1 | `rolling(20)` |
| `ema_gap` | m_t / EMA20_t − 1 | `ewm(span=20, adjust=False)` |
| `rsi` | Wilder RSI(14) on m_t − m_t−1 | `diff(1)`, `ewm(alpha=1/14, adjust=False)` |
| `macd_hist_bp` | (EMA12 − EMA26 − EMA9 of that) / m_t, in bp | `ewm(adjust=False)` |
| `boll_z` | (m_t − SMA20) / σ20 (population σ) | `rolling(20)` |
| `rvol_bp` | σ of the last 20 `ret_1`, in bp | `rolling(20)` on `ret_1` |
| `spread_bp` | (ask − bid) / mid at t | `shift(0)`; a one-sided book carries the last two-sided one forward (`ffill`) |
| `imbalance` | (bid size − ask size) / (bid size + ask size) at t | `shift(0)`, `ffill` |
| `micro_gap_bp` | (microprice − mid) / mid, in bp | `shift(0)`, `ffill` |
| `ref_gap_bp` | (m_t − mid_t) / mid_t, in bp | `shift(0)` |
| `vol_10` | log(1 + volume over the last 10 ticks) | `rolling(10)` |
| `tod` | t / 2400 | known at t |
| `link` | for GOOGL, AMZN and TSLA: the signed return of their leader (AMD, NFLX, MSFT) over its lag (6, 8, 4 ticks); 0 otherwise | leader's `shift(lag)` |
| label | log(m_t+61 / m_t+1) | `shift(−1)`, `shift(−61)`: label only |

`X.std(0)` on all 370,000 rows, printed before training (`results/x_std.csv`). The scaler itself is fit on training rows only (section 5):

| Feature | std | Feature | std |
|---|---|---|---|
| `ret_1` | 0.000362 | `rvol_bp` | 3.16 |
| `ret_10` | 0.000888 | `spread_bp` | 13.6 |
| `ret_60` | 0.00614 | `imbalance` | 0.130 |
| `sma_gap` | 0.000941 | `micro_gap_bp` | 2.94 |
| `ema_gap` | 0.000917 | `ref_gap_bp` | 14.5 |
| `rsi` | 25.1 | `vol_10` | 1.44 |
| `macd_hist_bp` | 1.61 | `tod` | 0.267 |
| `boll_z` | 1.57 | `link` | 0.000912 |

The scales differ by five orders of magnitude, which is why the scaler belongs inside the pipeline.

### How many settings we tried

- Windows and thresholds: 13 window settings (returns over 1, 10 and 60 ticks; SMA 20; EMA 20; RSI 14; MACD 12/26/9; volatility 20; volume 10), one label horizon (60) and one fee threshold (12 bp round trip). That is 15 settings, each tried once and fixed before the first fit.
- Link lags: the lags in `link` come from the week-8 link scan (`scripts/find_links.py`), not from this data.
- Decision rule: the trade is the most likely class; no probability threshold was tuned.
- Models: 5 configurations, one hyperparameter set per rung, plus the 2 baselines. Three more fits were audits, not candidates: two shuffled K-folds and one shuffled-label control.
- The log: `results/trials.csv` records every fit the script made.

## 3. Walk-forward

```python
TimeSeriesSplit(n_splits=6, gap=370)     # rows sorted by session, tick, symbol
```

Each session has exactly 370 rows, so the 370-row embargo always contains at least one whole session. No session has rows on both sides of a split, and the script asserts it. Training grows from 52,488 rows (about 142 sessions) in fold 1 to 316,773 in fold 6, and every test fold is 52,857 rows (about 143 sessions). In all, 858 sessions are predicted out of sample.

The two baselines are fitted on each training fold like a model, so they get a log-loss and an AUC as well. Always-up predicts the training class shares and always buys. Momentum predicts the class shares conditional on the sign of `ret_60`, and buys after a rise and sells after a fall.

The ladder's rule was fixed in advance: a rung is kept if its mean out-of-sample ROC-AUC beats the last kept rung's, and it is ahead in at least 4 of the 6 folds.

## 4. Results

### The metric panel

Each row is the mean over the 6 test folds; the dispersion follows below.
- Classification metrics: macro-averaged over the three classes.
- Hit rate: the share of trades whose direction was right.
- P&L: at the label level, side × r minus the 12 bp round-trip fee, in basis points of one share's price, summed over a fold. It does not pay the spread; the backtest below does.
- Sharpe: the mean over the standard deviation of per-session P&L.
- Turnover: the share of decisions that trade.
- Max drawdown: taken on the fold's cumulative P&L.

| Model | Accuracy | Precision | Recall | F1 | ROC-AUC | Log-loss | Hit rate | P&L (bp) | bp / trade | Sharpe | Turnover | Max DD (bp) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| always up | 0.402 | 0.134 | 0.333 | 0.191 | 0.500 | 1.088 | 0.499 | −650,053 | −12.3 | −1.83 | 1.00 | 651,035 |
| momentum | 0.402 | 0.134 | 0.333 | 0.191 | 0.514 | 1.087 | 0.524 | −527,985 | −10.0 | −3.11 | 1.00 | 528,145 |
| logistic | 0.450 | 0.461 | 0.414 | 0.399 | 0.612 | 1.051 | 0.641 | +14,601 | +0.90 | +0.19 | 0.31 | 4,274 |
| tree | 0.455 | 0.455 | 0.437 | 0.438 | 0.621 | 1.044 | 0.640 | −23,136 | −0.94 | −0.19 | 0.46 | 25,951 |
| random forest | 0.461 | 0.468 | 0.436 | 0.434 | 0.634 | 1.037 | 0.652 | +11,393 | +0.54 | +0.12 | 0.40 | 5,633 |
| **hist GB (kept)** | **0.473** | **0.474** | **0.448** | **0.445** | **0.650** | **1.018** | **0.640** | **−10,180** | **−0.47** | **−0.06** | **0.41** | **19,023** |
| MLP | 0.465 | 0.471 | 0.439 | 0.435 | 0.637 | 1.030 | 0.649 | +7,694 | +0.39 | +0.08 | 0.39 | 8,154 |

Fold-to-fold standard deviation of the main numbers:

| Model | AUC | Log-loss | Hit rate | P&L (bp) | Sharpe |
|---|---|---|---|---|---|
| always up | 0.0000 | 0.0009 | 0.0039 | 36,279 | 0.106 |
| momentum | 0.0009 | 0.0009 | 0.0016 | 10,005 | 0.194 |
| logistic | 0.0015 | 0.0011 | 0.0010 | 5,886 | 0.078 |
| tree | 0.0010 | 0.0008 | 0.0057 | 12,283 | 0.089 |
| random forest | 0.0022 | 0.0017 | 0.0060 | 5,071 | 0.042 |
| hist GB | 0.0040 | 0.0031 | 0.0045 | 3,451 | 0.021 |
| MLP | 0.0091 | 0.0089 | 0.0044 | 10,549 | 0.110 |

### The ladder, and the kept model per fold

| Rung | Mean AUC | Verdict |
|---|---|---|
| logistic | 0.612 | kept (first rung) |
| tree | 0.621 | kept: ahead of logistic in 6/6 folds |
| random forest | 0.634 | kept: ahead of the tree in 6/6 folds |
| hist gradient boosting | 0.650 | kept: ahead of the forest in 6/6 folds |
| MLP | 0.637 | dropped: ahead of hist GB in 0/6 folds |

| Fold | Train rows | Accuracy | F1 | AUC | Log-loss | Hit rate | P&L (bp) | Sharpe | Turnover | Max DD (bp) |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 52,488 | 0.470 | 0.443 | 0.644 | 1.023 | 0.633 | −11,885 | −0.066 | 0.419 | 20,438 |
| 2 | 105,345 | 0.475 | 0.444 | 0.647 | 1.019 | 0.637 | −12,593 | −0.088 | 0.401 | 15,753 |
| 3 | 158,202 | 0.469 | 0.440 | 0.649 | 1.019 | 0.641 | −7,086 | −0.039 | 0.402 | 22,445 |
| 4 | 211,059 | 0.475 | 0.448 | 0.653 | 1.016 | 0.646 | −11,990 | −0.069 | 0.408 | 17,330 |
| 5 | 263,916 | 0.477 | 0.448 | 0.654 | 1.014 | 0.639 | −12,882 | −0.078 | 0.410 | 26,139 |
| 6 | 316,773 | 0.472 | 0.445 | 0.652 | 1.016 | 0.641 | −4,643 | −0.035 | 0.416 | 12,031 |

The gain over the baselines shows up in every fold: the AUC ranges from 0.644 to 0.654 and creeps up as the training set grows. Every model beats both baselines on every prediction metric, and the gap is many fold standard deviations wide.

The ladder picked the model with the best AUC, but not the best P&L. Logistic regression and the random forest made money at the label level and gradient boosting lost a little, because it trades more often (41% of decisions against 31%) at a lower edge per trade. We kept the rule we wrote down and saved gradient boosting. Had we switched to the best P&L after seeing the table, that would have been a trial the count above doesn't include.

### Through the Week 4 backtester, with fees

`backtest_oos.py` replays all 858 out-of-sample sessions through the HW 4 engine (`run` in `homework/week4/backtest_parquet.py`).
- Decisions: each one is made by a model that never saw that session.
- Fills: an order sent at tick t reaches the venue at t + 1 and fills at the touch. It may pay up to 10 bp worse than the touch seen at t, and every fill pays the 6 bp taker fee.
- Positions: a decision sets a target of +10, 0 or −10 shares on top of the 20 granted, held until the next decision.
- P&L: reported against doing nothing, so the granted shares' drift cancels.

| Strategy | Total P&L | Per session | sd per session | Sharpe per session | t | Max drawdown | Fills per session | Fees per session |
|---|---|---|---|---|---|---|---|---|
| always up | −$101,575 | −$118 | $766 | −0.15 | −4.5 | $112,759 | 20 | $38 |
| momentum | −$1,448,682 | −$1,688 | $460 | −3.67 | −107.5 | $1,448,682 | 191 | $661 |
| logistic | −$468,362 | −$546 | $205 | −2.67 | −78.2 | $468,362 | 106 | $236 |
| hist GB | −$568,234 | −$662 | $378 | −1.75 | −51.4 | $568,234 | 157 | $332 |

![Out-of-sample equity](results/equity_oos.png)

Once the spread is paid, nothing beats doing nothing. The median spread in the history is 16 bp, so a round trip costs about 28 bp with the fees, against a gross edge of roughly 13 bp per trade for the logistic model. The models still lose about a third as much as the momentum rule, because they trade only when they expect a move. Always-up loses least only because it hardly trades: it buys once per symbol and holds.

The model predicts, but it isn't a strategy yet. By the course's own test, "if it does not beat the baseline after fees, it is not done", this one is not done. The next things to try would be to trade only when the predicted probability clears the cost, or to rest the orders as a maker instead of crossing. Both would be new trials, so we did not run them here.

## 5. Look-ahead audit

| # | How look-ahead could have crept in | What rules it out | Test (`homework/week8/test_hw8.py` unless noted) |
|---|---|---|---|
| 1 | The scaler fit on the full sample | `StandardScaler` sits inside the pipeline, which is refit on each training fold. Its `mean_` equals the training rows' mean, not the full sample's. | `test_the_scaler_is_fit_on_training_rows_only` |
| 2 | Label leakage from overlapping windows | Decisions are 60 ticks apart, and each label window, (t+1, t+61], ends before the next one starts. The splits cut at session boundaries with a whole session embargoed. | `test_label_windows_never_overlap_inside_a_session`, `test_no_session_is_on_both_sides_of_a_split`, `test_the_label_starts_after_the_decision_tick` |
| 3 | Forward-filled data, or a feature reading a later row | Every feature is a backward-only transform. The only fill is `ffill`, which carries the last two-sided book forward in time; there is no `bfill`. If every tick after T is changed (prices ×1.3, sizes and volume set to NaN), no feature at or before T moves. | `test_features_ignore_a_poisoned_future_on_a_real_session`; `tests/test_ml_trader.py::test_features_never_read_a_later_tick` |
| 4 | A forward as-of merge of events or news | We do not merge events or news into the features at all. In particular, we did not drop rows near halts, since a halt is not announced in advance and filtering on it would use the future. (HW 4's `asof_join.py` shows the forward "markout" join that would be the bug.) | No merge exists to test. Test 3 covers every input the features use. |
| 5 | Survivorship in the symbol list | The ten equities were chosen before looking at outcomes, and every session has all ten at every decision tick. The index and the IPO, which is listed partway through, are excluded. | `test_the_symbol_list_is_fixed_before_looking_at_outcomes` |

### Leakage gap

Shuffled 6-fold K-fold minus walk-forward, same model:

| Model | Shuffled K-fold AUC | Walk-forward AUC | Gap |
|---|---|---|---|
| logistic | 0.6118 | 0.6116 | +0.0002 |
| hist GB | 0.6533 | 0.6499 | +0.0034 |

The gap is small because the design leaves little to leak: labels don't overlap, and the sessions are independent. To show what the gap looks like when the design is wrong, we rebuilt 20 sessions with a label on every tick (455,800 rows), so each 60-tick label overlaps its 59 neighbours. We then fit a fully grown tree. Shuffled K-fold scores 0.618 accuracy, while walk-forward scores 0.372, below the 0.401 of always guessing the most common class. The shuffled split was scoring neighbours the tree had already seen.

### Shuffled-label control

With the training labels permuted in every fold, the kept model scores an AUC of 0.5003 and an accuracy of 0.399, which is the class baseline. `test_shuffled_labels_score_like_a_coin` checks this.

## 6. Model ops

### The artifact

- `models/signal_v1.joblib` holds the scaler and the gradient-boosting model as one pipeline, refit on all 370,000 rows after the walk-forward chose it.
- `models/signal_v1.json` records:
  - the version and the feature list;
  - the label (horizon, fee, rule);
  - `trained_through` (week-8 session 0999);
  - the creation time;
  - the git SHA of the training code;
  - the scikit-learn version and the seed;
  - the hyperparameters;
  - the walk-forward metrics, including the out-of-sample hit rate the drift monitor compares against;
  - the prediction timing;
  - the SHA-256 of the `.joblib` file.

### Loading it

In `team/ml_trader.py`, `MLTrader.__init__` calls `load_artifact` once; `on_tick` never touches the file (`test_the_model_is_loaded_once_and_never_on_a_tick` counts the calls). The seat falls back to the momentum baseline, with a cost filter (trade the sign of `ret_60` only when it moves more than the 12 bp round trip), if:
- the file or its metadata is missing;
- the metadata's feature list differs from `FEATURES`;
- the artifact is more than 30 days old;
- it fails to load;
- it expects a different number of features.

The reason is logged at start-up. There is one test for each case.

### The same features live and offline

`SymbolFeatures` replays a real session tick by tick and matches `session_features` to a relative error of 3 × 10⁻⁸. `tests/test_ml_trader.py::test_live_features_reproduce_the_training_features` checks the same on a synthetic session. Live, the seat takes one feature row per symbol per second (one venue tick), from the book snapshot and the prints on the venue.

### Timing

- Features: one update plus the 16-number vector takes 6 µs (p99 10 µs).
- One prediction: 3.2 ms at p50 and 5.8 ms at p99, on one thread (the figures recorded in the metadata). With scikit-learn's default thread pool it is 7.7 ms, because OpenMP spins up threads for a single row, so the seat pins it to one thread.
- Staggering: each symbol predicts once every 60 ticks, and the symbols are staggered 6 ticks apart, so at most one or two predictions land in the same 0.1 s tick.
- Logging: the time is logged once a minute with the other hot-path numbers.

### Drift

Each prediction is scored 60 ticks later against the mark. The seat logs a rolling hit rate over the last 200 traded predictions. It raises a `DRIFT` warning when that rate falls more than two standard errors below the recorded out-of-sample hit rate, 0.639. The deck's own example moved between 0.47 and 0.76 over 500-prediction windows, so an alarm on fewer than 50 predictions would be noise; the monitor waits for 50.

## 7. Limits

- The model is not profitable. It predicts, but it does not trade profitably once the spread is paid (see the Week 4 backtest in section 4), so it should not replace a Friday seat as it stands.
- The live inputs are approximations. The tick is approximated live by one sample per second, and `tod` by the seconds since the opening cross. A seat that joins late counts from its own first tick.
- The fee is one venue's. We used 6 bp. At the deck's 15 bp, the flat class would grow and the label would change; the model would need retraining, not reuse.
- The model may not transfer. It was trained on week-8 simulated sessions. The finale (week 9) adds futures, the desk's tells and news, and nothing here models them.
