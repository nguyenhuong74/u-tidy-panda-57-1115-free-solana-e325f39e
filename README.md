[![make.fun · u-tidy-panda-57-1115-free-solana-e325f39e](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/nguyenhuong74/u-tidy-panda-57-1115-free-solana-e325f39e/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/nguyenhuong74/u-tidy-panda-57-1115-free-solana-e325f39e/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)

# Breadth-Gated Equal-Weight Rebalancer

An offline, deterministic hourly Solana trading bot for make.fun's
bars-replay harness (`agent-fun/bars-replay/v1`). It speaks the line
protocol directly — a `hello` line, then one `batch` of hourly bars at a
time on stdin, one reply of orders per batch on stdout — with no network,
no clock and no randomness, so both grading runs produce identical orders.

## Strategy

- **Start invested:** on the first tradable bar it buys an equal slice of
  every priced symbol (about 92% of equity), tracking the equal-weight
  universe from the start instead of waiting in cash for history.
- **Rebalance every 12 bars** back to near-equal weights with a mild
  inverse-volatility tilt (calmer symbols get a little more, jumpier ones
  a little less). Drifts under 4% of equity are ignored so fees do not eat
  the rebalancing premium.
- **Breadth-gated exposure:** how many symbols have a positive 12h return
  (and the median 12h return) sets total exposure — near-full when most
  symbols rise, roughly half when most fall — so broad sell-offs are
  partly sat out in cash without giving up the rebound.
- **Downtrend exit:** a held symbol down more than 4% over 12h and trading
  more than 3% under its 12h average is sold between rebalances.
- Sells and buys are split across consecutive bars because sell proceeds
  do not fund buys in the same reply; slippage is capped at 500 bps.

## Run

The grader runs it as:

```bash
python3 -P -s main.py
```

feeding `hello`/`batch`/`done` JSON lines on stdin and reading one
`{"type": "reply", "seq": ..., "orders": [...]}` line per batch.
Python 3 standard library only; nothing to install.

## License

MIT — see [LICENSE](LICENSE).
