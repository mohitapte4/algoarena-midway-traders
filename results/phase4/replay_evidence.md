# Phase 4 replay evidence

Produced by `scripts/phase4_evidence.py` from the replays in `results/phase4/` (run with `scripts/replay_seats.py`, which serves the recording through `scripts/replay_session.py`'s loader). Times are tape time, Chicago.

## Session 7 (Nov 13): every flash on the tape

| tape | symbol | pct | broker | trader_1 | trader_2 | live trader_1 | live trader_2 |
|---|---|---|---|---|---|---|---|
| 15:41:53 | META | 0.022404 | sell 10 @ 602.04 after 59 ms | sell 10 @ 602.04 after 3 ms | sell 10 @ 602.04 after 1 ms | 0 ms | 0 ms |
| 15:48:26 | NFLX | 0.020533 | sell 10 @ 767.17: refused by its risk gate (exposure) | no order | sell 6 @ 767.17 after 1 ms | 0 ms | 0 ms |
| 15:57:23 | GOOGL | 0.020076 | sell 10 @ 176.46 after 65 ms | sell 10 @ 176.46 after 0 ms | sell 10 @ 176.46 after 1 ms | 0 ms | 0 ms |
| 16:05:48 | NFLX | 0.016765 | sell 10 @ 685.08: refused by its risk gate (exposure) | no order | sell 6 @ 685.08 after 1 ms | no order | 0 ms |
| 16:10:58 | AMZN | 0.01801 | sell 10 @ 201.25: refused by its risk gate (exposure) | sell 10 @ 201.25 after 2 ms | sell 10 @ 201.25 after 1 ms | 0 ms | 0 ms |
| 16:15:24 | NFLX | -0.024987 | buy 5 @ 641.89: refused by its risk gate (exposure) | buy 10 @ 641.89 after 1 ms | buy 10 @ 641.89 after 1 ms | 0 ms | 0 ms |
| 16:21:46 | ORCA | -0.016543 | no room (exposure limit): quotes pulled | buy 10 @ 27.03 after 1 ms | buy 10 @ 27.03 after 1 ms | 0 ms | 0 ms |
| 16:25:12 | GOOGL | -0.017957 | no room (exposure limit): quotes pulled | buy 10 @ 169.73 after 1 ms | buy 10 @ 169.73 after 2 ms | not connected | not connected |
| 16:28:27 | AMD | -0.020963 | no room (exposure limit): quotes pulled | buy 10 @ 133.22 after 1 ms | buy 10 @ 133.22 after 1 ms | not connected | not connected |

Replay: an order within 5 s on broker 2/9, trader_1 7/9, trader_2 9/9.

## Session 8 (Nov 20): the LUNA bookbuild and the link orders

- trader_1: IPO_OPEN on the tape at 15:43:34; replayed seat: `20:57:33  INFO    IPO    LUNA: indicate 200 of 3000 shares up to $52.00 (range $45.00-52.0`
- trader_2: IPO_OPEN on the tape at 15:43:34; replayed seat: `20:57:33  INFO    IPO    LUNA: indicate 200 of 3000 shares up to $52.00 (range $45.00-52.0`

Link orders in the replay, and whether the follower's mark on the tape moved the way the order bet within the lag plus two ticks (moves of zero are not counted):

- trader_1: 55 link orders, 42/54 right (78%)
- trader_2: 55 link orders, 42/54 right (78%)

The first link orders:

| seat | tape | order | leader | leader move (bp) | follower mark then | right |
|---|---|---|---|---|---|---|
| trader_1 | 15:40:26 | buy 2 AMZN @ 181.97 | NFLX | -24.3917 | 182.385 -> 182.483 | yes |
| trader_1 | 15:40:28 | buy 2 AMZN @ 182.15 | NFLX | -5.80665 | 182.479 -> 182.483 | yes |
| trader_1 | 15:40:39 | sell 2 AMZN @ 183.53 | NFLX | 20.0055 | 182.518 -> 181.698 | yes |
| trader_1 | 15:40:40 | sell 2 AMZN @ 183.53 | NFLX | 4.36083 | 182.205 -> 181.698 | yes |
| trader_1 | 15:40:44 | buy 2 AMZN @ 181.79 | NFLX | -22.8323 | 181.631 -> 181.908 | yes |
| trader_1 | 15:40:46 | buy 2 AMZN @ 181.62 | NFLX | -13.8815 | 181.625 -> 182.096 | yes |
| trader_1 | 15:40:48 | buy 2 AMZN @ 181.62 | NFLX | -15.4926 | 181.694 -> 182.100 | yes |
| trader_1 | 15:40:54 | buy 2 AMZN @ 181.67 | NFLX | -5.34583 | 182.098 -> 182.331 | yes |
| trader_1 | 15:42:07 | buy 2 AMZN @ 182.28 | NFLX | -6.14256 | 182.576 -> 182.381 | no |
| trader_1 | 15:42:15 | sell 2 AMZN @ 183.4 | NFLX | 6.17899 | 182.281 -> 182.132 | yes |
| trader_1 | 15:43:11 | buy 2 AMZN @ 182.33 | NFLX | -14.944 | 182.545 -> 182.684 | yes |
| trader_1 | 15:44:05 | buy 2 AMZN @ 182.22 | NFLX | -5.00062 | 182.574 -> 182.723 | yes |

