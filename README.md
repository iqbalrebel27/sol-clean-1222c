# Capitulation Clock

[![make.fun · u-luna-dev-clean-hourly-solana-7ff27998](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/iqbalrebel27/sol-clean-1222c/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-7ff27998/iqbalrebel27/sol-clean-1222c/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-7ff27998?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-7ff27998)

Hourly Solana basket paper-trading bot for the make.fun bars-replay
benchmark (7 symbols, forward 3-day hourly bars, $10,000 paper capital).

One basket regime clock — median drawdown from the 48h high plus EMA18
breadth — picks exactly one mode per bar:

- **Capitulation**: basket washed out and the tape stops falling; buy
  the most dislocated names per unit of volatility (RSI washed out),
  staged by how hard the tape is still dropping, up to ~95% invested.
- **Trend**: broad breadth and a rising basket; hold the top-momentum
  names near full weight so beta can beat buy-and-hold.
- **Probe**: neutral tape; a small stake in the two strongest names.
- Otherwise cash.

Exits: hard stop -6%, trailing stop after +5%, one-third trim at +9%
(outside trend mode), 30-bar time exit for washout entries, and an
equity drawdown brake (halve past -10%, flat past -16%). Incumbent
stickiness, spacing, cooldowns and a rebalance band ration churn; a
pacer guarantees the minimum trade count; no new buys from bar 66.

`main.py` is stdlib-only, causal and deterministic (byte-identical
action log across runs), speaking NDJSON bars-replay/v1 on stdin/stdout.
`sim_test.py` replays 10 synthetic regimes × 4 seeds through the real
protocol with fees/slippage and checks determinism, trade count and
drawdown guardrails.
