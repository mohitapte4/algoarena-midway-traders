# Run-book: when a seat misbehaves live

Two failures we have actually had, each written as symptom → diagnosis → action. The
bot handles both without help; the human steps are for when it can't. Every
automatic action has a regression test in `tests/test_runbook.py`, so CI fails if
a change stops the bot doing what this page says.

The kill switch can always be tripped by hand: `touch KILL_<seat id>` in the repo
root, or `touch KILL` for every seat. To clear it, delete the file and restart the
seat (RISK.md).

## RB1. My bot disconnected

**Symptom.** WARNING lines from `team/reconnect.py`, one per attempt:
`home: connection dropped (...) — reconnecting in 2.0s (attempt 2)`. `scripts/monitor.py`
turns the seat red if the process has stopped writing its journal.

**Diagnosis.**
1. Is the process still alive? If the monitor row has stopped updating and the
   terminal is back at a prompt, the seat crashed. The traceback is at the end of
   `logs/<seat>_<time>.log`.
2. Read the reason in the WARNING line:
   - `connection dropped` / `connection closed cleanly`: a link that was up has
     gone. It counts towards the kill switch.
   - `cannot connect (...)` or `handshake rejected (...)`: the venue is down or
     refusing us (wrong URL or token). It does not count, so an outage can't trip
     the kill switch.
3. One link or all of them? Each line names its venue. One team venue dropping
   is their server. Every link dropping at once is our network.

**Action (the bot does this).**
- It redials after 1, 2, 4, 8, 16, then 30 s at most (±20% jitter). A link that
  stayed up 30 s starts again from 1 s.
- While a link is down, the router sends that venue nothing, and the seat keeps
  trading on the others.
- On reconnect it forgets its resting orders, because the venue's
  cancel-on-disconnect has pulled them. It then quotes again from scratch.
- 6 drops on one link within 300 s trip the kill switch: no new orders, and no
  flatten. It clears by itself after 120 s with no new drop. Nov 6, our worst day,
  peaked at 4.

**Action (you).**
- Process gone: restart it with the same `make live-momentum` / `make live-meanrev`
  command.
- `cannot connect` for more than 2 minutes: check `.env` and the venue URL, then
  run `make test-remote CODE=...`.
- A flapping link you want out of the way now: `touch KILL_<seat id>`.

**Tests.** `test_rb1_a_drop_redials_with_doubling_waits_and_is_counted`,
`test_rb1_a_venue_that_refuses_us_backs_off_to_the_cap_and_is_not_a_drop`,
`test_rb1_a_link_that_held_resets_the_backoff`,
`test_rb1_a_reconnect_forgets_the_orders_the_venue_pulled`,
`test_rb1_six_drops_in_five_minutes_stop_the_seat_until_the_link_holds`.

## RB2. The book disappeared / the price went stale

**Symptom.** The seat stops trading one name and nothing in the log says why.
Or the log shows
`STALE  TSLA: best bid/ask (..) unchanged for 60s: no new positions in it until it moves`.
On the dashboard, the name's book is empty, one-sided, or not moving.

**Diagnosis.**
- **Empty or one-sided book.** The name's market maker has disconnected and
  cancel-on-disconnect pulled its quotes. There is no price to trade at.
- **Frozen touch.** The maker died with cancel-on-disconnect off, so its quotes sit
  in the book and never move. The numbers look fine, but they are dead.
- **Every name frozen at once** is our own feed: see RB1.
- **A bad print** (NaN, 0, negative) comes from a feed or replay glitch.

**Action (the bot does this).**
- No touch on a side means no order on that side, since an order needs a price.
  A one-sided book is traded only on the side that is there. Positions are held,
  and nothing is dumped into an empty book.
- A touch unchanged for 60 s (`STALE_SEC`) blocks new positions in that name.
  Exits still run: stop-loss, take-profit and max-hold. It resumes when the
  touch moves (`STALE  TSLA: the touch moved again`).
- A NaN, inf, 0 or negative mid never reaches the moving averages. If an average
  is not finite, the seat takes no view. The order gate refuses any price that
  is not a positive finite number.

**Action (you).** If you hold a large position in a name that has been stale for
more than 5 minutes, check the dashboard. If its maker has gone, trip
`KILL_<seat id>` rather than wait for a stop that needs the price to move.

**Tests.** `test_rb2_an_empty_book_sends_nothing_and_keeps_the_position`,
`test_rb2_a_frozen_touch_blocks_new_entries_until_it_moves`,
`test_rb2_a_frozen_touch_still_lets_a_position_out`. Also in `tests/test_my_bot.py`:
the one-sided, zero/NaN price, vanishing-book and bad live-mid tests.
