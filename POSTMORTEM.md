# Midway Traders: season postmortem

Team (2026Autumn 21): Mohit Parag Apte, Amy Wang, Akshay Shivdasani, Hoang Son Pham.
Repo: https://github.com/mohitapte4/algoarena-midway-traders/tree/season-final (tag `season-final`).
Demo video: https://www.youtube.com/watch?v=MGLcqN8u0_Y

Times are Chicago time. Finale figures come from our seats' journals (`logs/*_20261203_*.jsonl`) and the recorded house-venue
tape; `results/finale/README.md` lists the scripts, inputs and outputs.

## 1. Strategy

We ran three seats and no exchange: a market maker (`broker`, $400k), a momentum trader (`trader_1`, $300k) and a mean-reversion
trader (`trader_2`, $300k). With no evidence yet for either trading strategy we split the traders evenly, and the broker got the
most because inventory is what kills a market maker. The plan was to be patient at the touch: every seat rests its orders, so it
pays no taker fee and collects the rebate, and a trader only opens a position when the signal covers the round trip. Over the
season we added event reactions, flash trades, halt handling, IPO bids and fee-aware routing, and for the finale both traders ran a
headline classifier and a rule for the house desk's tells. The broker came closest to justifying its allocation: it had the best
score of our three seats, though its trading made only +$382 on $3.3M of quoting, less than the $1,627 of net rebates it earned.
The even trader split didn't work: both seats sent the same news and tell orders to the same venues, doubling the exposure on
one view.

## 2. Result, risk-adjusted

The monitor's P&L is net worth against the first open a seat saw, and it counts every share a venue grants at a session open as
profit. Each team venue granted 6 shares of every name at its open, and they opened again at 16:00:26, just after the block. So we
look at the block itself (13:10:30 to 16:00, net worth summed over each seat's venues) and at what our fills made against holding
what we were granted (`scripts/finale_trading_pnl.py`: the cash from the block's fills, plus the inventory they leave marked at
16:00, less the inventory carried in marked at 13:10, with each venue's fees). The score is the exchange's `score_equity` on that net worth every 60 ticks, as the leaderboard
samples it (`scripts/finale_risk_score.py`).

| Seat | Fills | Traded notional | Our trading | Block change | Block return | Max drawdown | Risk-adjusted |
|---|---|---|---|---|---|---|---|
| broker | 3,865 | $3.30M | **+$382** | +$14,284 | +1.47% | 0.82% | **+0.023** |
| trader_1 | 2,651 | $2.59M | **−$6,155** | +$6,675 | +0.55% | 0.88% | **−0.062** |
| trader_2 | 1,210 | $1.33M | **+$793** | +$17,386 | +1.40% | 0.94% | **+0.017** |
| **Team** | 7,726 | $7.21M | **−$4,980** | +$38,345 | | | |

Over the block, holding what we were granted made about $43,300, and our own trading lost $4,980 on $7.2M traded, about −7 bp.
trader_1 scores below zero because +0.55% over 100 snapshots is less than idle cash earns (0.012% a snapshot). The monitor ended
at +$361,744, but $323,399 of that came from outside the block, mostly the 16:00 grants (`finale_risk_score.json`). No seat tripped its kill switch or
daily-loss stop. By strategy, entries and exits together (`scripts/finale_by_purpose.py`):

| Strategy, against holding the grant | trader_1 | trader_2 |
|---|---|---|
| News | +$2,448 | +$1,833 |
| Scheduled-event ride or fade | +$1,688 | — |
| Desk tells | −$221 | −$573 |
| Crossover or mean-reversion quotes, with their stops | **−$9,763** | +$664 |
| Other: flash trades, event reactions, starters, untagged fills | −$307 | −$1,131 |
| **Total** | **−$6,155** | **+$793** |

**The season.** We finished 4th of 21 rows on the team leaderboard, 3rd of the 18 student teams, at $4,954,551 of net worth:
+$4,595,310, or +1,279%. That table ranks by return, and every row but one is up more than 140%, the house's own flow bots
(+1,053%) included, because every grant at every session open counts.

## 3. What the leaderboard taught us

**Crossover quotes.** trader_1's resting crossover quotes filled 1,238 times for $1.0M and lost $10,535 (their stops won back
$772). In a market with 5% velocity halts and a 31% session move, a quote resting at the touch is a free option for whoever trades
first. We think most of those fills were adverse, but we never measured markouts to prove it, and the 10/40 windows were never
retuned for the finale.

**Desk tells.** Our tell orders went the rule's way 85% of the time (§4) and still lost $794, because the exits gave back more than
the entries made (−$2,083 against +$1,289). The orders rest at the touch on the block's side, so when the rule is right the price
tends to run away before they fill. We think the fills leaned toward the times it was wrong, and the exit waits until the desk has
worked back to flat, which hands back the block's move.

**Opponents.** On the house tape the busiest participants after the house broker and desk were the four `smo_trader` seats, with
about 2,100 prints between them against our 76. SMO still finished 9th (+812%), below us. The four teams that ran their own
exchange earned $36k to $52k each in venue revenue and finished between 13th and 20th. If their P&L splits like
ours, grants decide the table, not trading volume or venue revenue.

**Shocks and halts.** The house venue had velocity halts on AMD (three), AAPL and INTC, session-band halts on VLTA (25.9%) and TSLA
(three, up to 31.5%), five flashes, two earnings moves and the econ print. We never sent an order into a halted name.

Akshay traced one halt end to end. At 13:30:08 `feed-8770` halted AAPL after a 5.3% move in 60 s. Until it resumed at 13:35:08,
trader_2 sent no AAPL orders there and 11 in five other names, yet its first and last snapshots in the halt both show 24 AAPL
shares. The block is per venue: it sold 5 AAPL on `feed-8769` at 13:30:24, since that venue didn't halt AAPL until 13:31:00. The
seat stopped sending but carried the position through the halt, and nothing on our monitor put the two side by side. An offline
test injects a halt between a buy signal and its send, checks nothing goes out, then resumes, waits 10 s and checks a fresh order
is sent
([journal](https://github.com/mohitapte4/algoarena-midway-traders/blob/e86eb0ad7abe69a9a8e145209b57bc4268f0e0f0/logs/midway_traders_trader_2_20261203_124725.jsonl),
[test](https://github.com/mohitapte4/algoarena-midway-traders/blob/e86eb0ad7abe69a9a8e145209b57bc4268f0e0f0/tests/test_week5.py#L60-L77)).

**The outage.** At 15:32 the laptop running all three seats started going to sleep. Every log pauses for 77 s, writes once at
15:33:43 and stops, and the seat's timer shows one 784.7 s gap between ticks. We were down until 15:46:39, when every link
reconnected by itself within 8 s and passed its book check. We were connected 91.5% of the block, over the 80% bar, but nothing in
our code could have prevented it.

**IPOs.** ORCA (Oct 23) was 1.48× oversubscribed, cutting our 200-share bids to 143, and opened flat. VLTA (Nov 6) was 2.37×
(86 each). LUNA (Nov 20) was 1.77× (114 each at the $52 top) and listed at $63.01. Our first LUNA exit was rejected
because its price band came from the offer, not the live mark; the resend 11 s later sold at $63.47 for +$2,145. Bidding at the top cost nothing, but the pro-rata cut was large every time.

## 4. Machine learning: the house desk's tells

A tell is a house-desk print of 8 shares or fewer with no other desk print in that name in the same tick or the three before. The
label is the side, relative to the tell, of the desk block that starts exactly 3 ticks later, or none; a block is 3 or more
consecutive ticks of one-sided desk prints at one size of 9 or more. We didn't label with the mark, because the desk works back to
flat after a block and that move contaminates a price label. The features are the tell's size and whether the previous tell in the
name was on the same side, and the model is the majority label in each of the 16 cells (a depth-2 tree). We split by session:
train on 0–139 (70,852 tells), test on 140–199 (30,208).

| Rule (60 test sessions) | Hit rate on the block label |
|---|---|
| **Ours** | **77.5%** (21,522 calls); **84.5%** on sizes 3–6, which we trade; 73.1% to 84.2% by session, median 77.6% |
| Follow / fade the tell | 50.1% / 49.9% |
| 10-tick momentum / always buy | 50.3% / 50.3% |

On the naive label (the mark 8 ticks later) 10-tick momentum looks like 55.2%, and that goes away against the block. The seats'
`team.desk.DeskWatch` reproduces all 101,060 tells and calls in the history.

**Live.** The tape we recorded stops at 14:26, so this covers the block's first 76 minutes. On it the rule was right on 78.1% of
the 73 tells it called that had a block after them. Our seats produced 124 scored moments (a nonzero net order side in the name over the 8 ticks after a tell), and 84.7% went the rule's way, against a
bar of 50 at 65%. Each trader saw 1,255 tells on the house venue and traded 239.

## 5. The news tape

**Model.** `news_v1` is TF-IDF on words (1–2 grams) and characters (3–5 grams) into a logistic regression, trained on the 1,000
practice headlines (`scripts/train_news.py`). A top class under 0.5 counts as neutral. In 5-fold cross-validation on the practice
set it got 99.7% accuracy and traded 0.5% of neutral headlines; the course's word lexicon got 89.4% and traded 8.5%.

**Live replay** (`scripts/finale_journals.py`). The house venue had 30 headlines. 25 reuse a practice template with the names and
numbers changed, so their practice tone is the truth, and we labelled the other 5 by hand. The model matched on 29 of 30, and on
all 143 templated headlines across every venue. Both traders sent an order in the model's direction 0.7 s after each headline:
1 share on the house venue, where taking cost 400 bp, and 10 on the team venues, where it cost 6–9 bp. Over the next 60 s our net
side was right on 24 of 26 directional headlines (92.3%), and we traded none of the 4 neutral ones. The misses were "Microsoft
fails to win approval for flagship device in Japan" (p = 0.49, just under the cutoff) and "Kinzie Research lifts Tesla estimates",
16 s into a TSLA halt. News made $4,281, more than any other strategy. The impact lands 20 to 40 ticks after a headline;
we held about 90 s, through it.

**Part A, against the brief's bars, from our journals.** Connection: 91.5% of the block (bar 80%). Futures: no order in
ARENA-10, where we stayed flat on purpose. Tells: 124 scored moments, 84.7% in the rule's direction (bar 50 at 65%). News: 24 of 26
directional headlines right and none of the 4 neutral ones traded.

## 6. Another month

Ranked by how sure we are that the change pays for the hours it takes:

1. **Run the seats on something that can't sleep**, a small cloud VM or the laptop on mains power with sleep off. The 14-minute
   outage was our biggest loss of exposure, and this is the cheapest fix here.
2. **Gate or retire the crossover quotes in fast markets.** They lost $9,763, nearly twice the team's whole trading loss. We'd measure
   markouts on the recorded tapes first, and if the fills are adverse, stop quoting a name for a few minutes after a halt, flash or
   velocity move.
3. **Exit tell trades into the block.** We were right 85% of the time and still lost. Offering the shares back while the block is
   printing, before the desk works back to flat, should keep the move, and sizing by cell would lean on the 84.5% sizes.
4. **Trade news bigger where taking is cheap.** It was right 92% of the time on 10 shares. We'd size toward the 2% order limit and
   test on the practice set whether a lower neutral cutoff catches the MSFT headline without trading neutral ones.
5. **One seat per signal.** News and tells on one trader, mean reversion only on the other, halving the duplicated fees.
6. **Show what we're carrying.** The monitor counted granted shares as profit and ended at +$362k, and we only learned afterwards
   that our trading had lost $4,980. It should show trading P&L against holding the grant, live, and, as Akshay proposed after the
   AAPL halt, a per-venue halt flag next to each position with its last marked dollar exposure and the age of that mark.

## Who did what

Mohit built trader_1's momentum strategy, the week 7 fast-market work, the decision journal and monitor, the HW 8 model, the finale's headline model and tell rule, and the HW 9 tests, CI and run-book. Amy built the
event layer and order gate, the books and reconciliation, the broker and trader_2, and the multi-venue routing. Hoang built the
Phase 3 risk guards (kill switch, gross limit, halt re-entry), wrote `RISK.md` and did the reconnect handling. Akshay did the week 5
halt handling and the broker's risk work, and wrote the AAPL halt analysis in §3 with its offline demo.
