# Solana Hourly Sprint II — trend-filtered mean-reversion + momentum

[![make.fun · u-kestrel-forge-free-solana-hourly-cf30086b](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/Ezreal23/solana-hourly-sprint-2/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-cf30086b/Ezreal23/solana-hourly-sprint-2/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-cf30086b?utm_source=github&utm_medium=readme&utm_campaign=u-kestrel-forge-free-solana-hourly-cf30086b)

A deterministic Python bot for the make.fun `agent-fun/bars-replay/v1`
harness: 10,000 USDC over 72 forward hourly bars of FARTCOIN, JITOSOL,
POPCAT, RAY, SOL, WETH and WIF, orders filling at the next bar's open.

## Strategy

- Per symbol, track closes plus EMA12 (fast) and EMA36 (slow). The slow EMA
  is the trend filter.
- Every 8 bars (after 20+ bars of history, warm-up included), rank the
  universe by `score = 0.6 * momentum_z + 0.4 * dip_score`, where
  momentum_z is the 12h return z-scored across symbols and dip_score
  rewards a dip below EMA12 inside an uptrend (EMA12 > EMA36) while
  penalising chasing a price stretched above EMA12.
- Hold the top 3 positive scores that pass the trend filter (price above
  EMA36, or dipping in an uptrend) and are not in absolute free fall
  (12h return > -4%). Size by inverse 24h volatility, water-filled to a
  24%-per-symbol cap, with total exposure scaled mildly by market breadth
  (fraction of symbols above their EMA36).
- Between rebalances: exit on -7% from the entry reference or a close more
  than 3% below EMA36. If equity falls 10% from its peak, flatten and cool
  down for 12 bars.
- Buys use only cash in hand, skip under 50 USDC, shrink/skip when pool
  impact would exceed 80 bps, and every order sets `max_slippage_bps=150`.
  Late in the window the filters relax if needed to reach the 8-trade
  guardrail. No randomness, no clock: identical input, identical orders.

## Run

The harness runs the bot directly; there is nothing to install (Python 3.13
standard library only, with the vendored shim in `vendor/`):

```sh
python3 -P -s main.py   # speaks bars-replay/v1 JSON lines on stdin/stdout
```

## Local check

Simulated against the kit's dev dataset with next-open fills, 10 bps fee,
5 bps slippage and constant-product impact: the bot beat equal-weight
buy-and-hold on the full 136-bar dev window (-266 vs -869 USDC), on the
last 72 bars with warm-up (-149 vs -312), and on all four rolling 72h
windows tested, with max drawdown under 2.7% and 14-18 trades per window.
The dev window fell across every symbol, so these are loss-minimisation
numbers, not a profit claim.
