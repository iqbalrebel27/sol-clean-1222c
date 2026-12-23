# Quiet Clock v2

[![make.fun · u-luna-dev-clean-hourly-solana-7ff27998](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/iqbalrebel27/sol-clean-1222c/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/iqbalrebel27/sol-clean-1222c/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)

Hourly Solana basket paper-trading bot for the make.fun bars-replay
benchmark (7 symbols, forward 3-day hourly bars, $10,000 paper capital).

v1 churned 41 trades for -3.8%: small probes and washout buys into a
still-falling tape bled fees and stop-outs. v2 trades only strong
signals and otherwise sits in cash:

- **Trend**: breadth ≥5/7 with the basket rising on 6h and 12h; hold
  the top-4 momentum names near full weight (scaled down when basket
  volatility is extreme), with loose hysteresis so winners are held.
- **Capitulation**: deep basket washout (median DD48 ≤ -12%) AND the
  tape has actually turned up (basket 3h > +0.5%); buy the most
  dislocated names per unit of volatility, staged.
- **Probe**: only an unusually strong leader (momentum > +4.5%, above
  its EMA); otherwise neutral tape means cash.

Exits: hard stop -4.5% (-7% in trend), trailing stop after +4%, 36-bar
time exit for washout entries, equity brake (halve past -7% DD, flat
past -12%). No trims, no small top-ups, wide rebalance bands, 8-bar
spacing, 14-bar stop cooldowns and anti-rotation holds keep churn
roughly half of v1 in simulation; a late pacer guarantees the minimum
trade count; no new buys from bar 62.

`main.py` is stdlib-only, causal and deterministic (byte-identical
action log across runs), speaking NDJSON bars-replay/v1 on stdin/stdout.
`sim_test.py` replays 10 synthetic regimes × 4 seeds through the real
protocol with fees/slippage and checks determinism, trade count and
drawdown guardrails.
