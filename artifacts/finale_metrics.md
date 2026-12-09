| Metric | Value | Note |
|---|---|---|
| Total return | +0.0220% | $100,000.00 to $100,022.04 |
| Volatility of returns | 6.407e-06 a tick | 3.598e-05 per 60-tick snapshot |
| Sharpe-like | +0.769 | mean / pstdev of tick returns x sqrt(ticks), not annualised |
| Max drawdown | 0.0193% | peak to trough, per tick |
| score_equity risk_adjusted | -0.9461 | 35 snapshots, 60 ticks apart; the sim pays no cash interest, so never trading scores -1.00 |
| ... with the venue's cash interest | +0.0344 | the same curve plus 2e-6 a tick, as a live venue pays; never trading scores -0.02 (the last snapshot is 20 ticks) |
| Turnover | 0.21x | $21,290.13 traded over 18 fills |
| Fees: taker cost | $10.65 | 18 of 18 fills took liquidity (market orders) |
| Fees: maker rebate | $0.00 | the simulator pays no rebate and our orders never rest |
| P&L before fees | +$32.68 | +$22.04 after $10.65 of fees |
