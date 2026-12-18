[![make.fun · u-tidy-panda-57-1115-free-solana-e325f39e](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/mohamad824/u-tidy-panda-57-1115-free-solana-e325f39e-v1/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/mohamad824/u-tidy-panda-57-1115-free-solana-e325f39e-v1/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)

# Regime-Gated Solana Momentum

A deterministic, long-only hourly trading bot for the
`agent-fun/bars-replay/v1` replay protocol. It reads a `hello` line and
then one `batch` line per bar on stdin, and answers each batch with a
single `reply` line containing its `orders` for that bar. Orders fill
at the next bar's open, so every decision uses only bars already seen.

## Strategy

- **Multi-horizon momentum:** 3h/6h/12h log returns, each normalised by
  the symbol's own hourly volatility, plus an EMA trend term. Scores
  are smoothed so one noisy bar cannot flip the book.
- **Regime filter:** cross-sectional breadth, median drift, and median
  volatility scale gross exposure from near-full in a broad uptrend
  down toward cash when most symbols fall together — the main defence
  against a fully invested buy-and-hold book in a falling window. A
  drawdown guard cuts exposure further if equity falls from its peak.
- **Mean-reversion adjustments:** names stretched far above their fast
  EMA (in volatility units) are penalised, never opened into, and
  trimmed; a shallow dip inside an intact uptrend earns a bonus.
- **Volatility-target sizing:** up to five positions, weights inverse
  to volatility and capped below the harness weight cap, staged entry
  (first tranche, then a top-up if the signal survives), wide
  rebalance bands, and a minimum ticket size so the per-side fee plus
  slippage stays small next to the move being traded. Order size is
  also capped against pool depth, and shrinks after a slippage
  rejection.
- **Exits:** volatility-scaled hard stop, trailing stop after a real
  gain, broken-signal exit after a minimum holding period, and a
  cooldown before re-entering a stopped-out symbol.

No randomness, no network, no files read: the same bar stream always
produces byte-identical replies.

## Run

```sh
python3 main.py < bars.ndjson
```
