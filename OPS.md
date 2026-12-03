# Phase 4: Scale and operations

Team: Midway Traders (2026Autumn 21), Mohit Parag Apte, Amy Wang, Akshay Shivdasani, Hoang Son Pham. The evidence behind every number is in `results/phase4/`.

## Hot path

`scripts/profile_hot_path.py` feeds a recording to a real seat the way `TeamBot` does live: snapshots into the engine's `MarketData` and the seat's `on_mark` and `on_book` hooks, events to `on_event`, and `on_tick` every 0.1 s of tape time, timed with `perf_counter_ns`. We report the median of three runs, each in a fresh process, on the Week 7 tape (29,977 ticks).

| µs per tick (mean, p99) | before: Nov 6 code (`24bc10f`) | today, windows rebuilt each tick | after: today, O(1) windows |
|---|---|---|---|
| mean reversion | 671, 2,029 | 234, 822 | **51, 128** |
| momentum | 45, 91 | 498, 1,487 | **52, 131** |

Mean reversion is 13 times faster. The old seat called `statistics.pstdev` on 20 mids for every symbol on every tick; now the mean and variance are running sums, updated in 1.3 µs per book update (`team/rolling.py`). The old momentum seat was already cheap, because it used the built-in `sum` over list slices. Today's seat does much more per tick (profit exits, link cues, flashes, the kill switch) at the same cost. The middle column isolates incremental state: the same code rebuilding its windows costs 4.6 to 9.6 times more. `momentum_after_cprofile.txt` shows where the time goes now. Live, the bot's own meter reads more (226 µs median on Nov 20), mostly because each tick starts on a cold, idle core and also pays for logging. That is still far inside the 100 ms tick.

## Logging and monitoring

Every seat now writes a journal beside its text log, `logs/<seat>_<time>.jsonl` (`team/journal.py`). It has one JSON line per order, fill, cancel, reject, broker requote, IPO bid and session event, and a state line every 10 s. An order line carries its reason, the numbers behind it (the averages, the z-score, the leader's move, the flash size) and the risk state; a state line carries net worth, P&L, positions, open orders, risk flags and message counts. `journal_sample.jsonl` is an extract.

`scripts/monitor.py logs/*.jsonl` shows a live health table, refreshed every 2 s, that marks a seat red when it stops writing or is halted, killed or stopped. `--png` draws a whole session (`monitor_week07.png`, `monitor_week08.png`). `--at 15:52:18` prints what each seat did and why around that time: on the Session 7 replay, it shows the −9.1% TSLA print and trader_1 selling 55 TSLA as a fade 3 ms later.

## CI

`pytest tests/ -q` and the import check, including `team.trader` and `team.broker`, run on every push. On commit `604b756`, CI passed 542 tests and skipped 2 (a network smoke check, and the saved-model test, which needs the scikit-learn version the model was built with): https://github.com/mohitapte4/algoarena-midway-traders/actions/runs/47026342000

## The upgrade

We built multi-venue routing (`team/routing.py`): each order goes to the venue with the best price after its fees. On Nov 20 the house venue charged 400 bp to take and 100 bp to make, against 7–10 bp to take and a 5–6 bp rebate on the team venues. trader_1's strategy venue paid it $164 in rebates against $102 in fees. The same resting fills on the house venue would have cost roughly $2,700–3,300. One thing went wrong: in the first five minutes, 16 link orders per seat still went to the house venue. Replayed through the Session 8 tape, 42 of the 54 judgeable link orders (78%) bet the way the follower's mark then moved, against the 60% the grader asks for.

The HW 8 model also exists (`team/ml_trader.py`, with a tested fallback), but it loses after the spread, so it is not in a live seat. We bought nothing in purchase window 2: we had no quota rejections in either session, and our Nov 13 flash orders drew no fills, so neither the $150,000 quota increase nor $250,000 colocation would have paid for itself.

## Sessions 7 and 8

| Session 7, Nov 13 | trader_1 | trader_2 | broker |
|---|---|---|---|
| messages / quota rejections | 36 / 0 | 55 / 0 | 2,915 / 0 |
| cancel bill at $0.05 | $0.45 | $0.75 | $70.40 |
| orders on the 9 flashes (live) | 6 | 7 | 5 of 6 seen |
| orders on the 9 flashes (replay, today's code) | 7 | 9 | 2 |

The broker's bill is nearly all requotes, since replacing a quote costs a cancel; that came to about one every 4 s per venue. All three seats lost their connection at 16:22 and came back at 16:37, which points to the machine running them, not to the bots. That cost the last two flashes and left us connected for about 84% of the block. trader_1's missed NFLX flashes were its concentration limit at work: it started the day 32 shares short. The broker's misses in the replay were its exposure limit. On Nov 20 both traders connected to all five venues and sent 81 link orders each; the only gaps were four reconnects of 1–32 s while one venue restarted. `replay_evidence.md` has every flash and link order in the replays.

## LUNA

ORCA (Session 3, Oct 23) taught us that the top of the range costs nothing, since the deal prices where the book clears. It also taught us that the pro-rata cut is large: 1.48 times oversubscribed turned our 200-share bids into 143 each. And it opened flat, so the take-profit never filled. VLTA on Nov 6 (2.37 times oversubscribed) gave 86 each. So for LUNA we kept 200 per trader at $52, the top of the $45–52 range, as a bid for about 90–140 shares that stays inside the team limit even if filled in full. We bid at 15:43:34, as the book opened.

LUNA priced at $52, 1.77 times oversubscribed, and each seat got 114. It listed at $63.01, 21% above the offer. The first exit order was rejected, because its price band came from the $52 offer instead of the live $63.26 mark. The resend 11 s later sold at $63.47: all 114 shares for trader_2 (+$1,308), and 73 for trader_1 (+$837), whose other 41 went later. Next time the band should come from the live mark on listing day.
