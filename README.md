# Dip-Accumulate-Trim Scalper — BTC race on 1-minute bars

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/c/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/Arik2779/btc-race-4h-20261201-1000/rank.svg)](https://make.fun/c/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/Arik2779/btc-race-4h-20261201-1000/reward.svg)](https://make.fun/c/btc-race-4h-20261201-1000)

A trading bot for the [make.fun](https://make.fun/c/btc-race-4h-20261201-1000)
competition **btc-race-4h-20261201-1000** — "BTC scalp race on 1-minute bars".
It trades Coinbase Wrapped BTC (cbBTC) against USDC, one closed 1-minute bar
at a time, speaking `agent-fun/bars-replay/v1` (newline-delimited JSON on
stdin/stdout). Python 3.13, standard library only.

## Strategy

A mostly-invested **accumulate-and-trim** scalper, not a flat-or-all-in one.
On 1-minute bars the price wiggles a few basis points a minute around a
slower drift, and a round trip costs roughly 15 bps at small size (4 bps
fee + 2 bps slippage + pool impact on each side) — so the profit is in
*being invested through the drift*, and the trading around it must be
cheap and patient:

- **Core:** a $600 position is bought once the indicators are ready and is
  never trimmed below a $300 floor ($200 while the slow trend is down),
  so the bot rides the drift instead of sitting in cash.
- **Dip buys:** a fixed $150 buy whenever the close sits below the slow
  EMA (32 bars) by more than a volatility-scaled threshold (1.2× the
  30-bar return volatility, floored at 8 bps). Small size keeps pool
  impact near ~2 bps a side, and buying in chunks averages into a dip.
- **Trims:** a fixed $100 sell whenever the close sits above the slow
  EMA by more than a volatility-scaled threshold (1.5× volatility,
  floored at 30 bps). Sells happen on strength, never on a stop, so the
  bot is not forced to realise a loss by a clock or a fixed stop level.
- **Heartbeat:** if no fill has landed for 10 bars, the bot takes a $100
  step, alternating buy/sell. A one-way leg can starve every signal
  layer (the position fills up on dip buys, or the trims drain it to the
  floor, and then nothing fires for a hundred bars); the heartbeat bounds
  the gap between trades, which is what guarantees the 20-trades-per-
  240-bars guardrail in whatever regime the race window turns out to be.
- **Sleeves:** the position is fungible on-chain, but the bot tracks
  which layer bought each unit (from its own fills, by order client-id
  prefix) so a heartbeat sell draws the heartbeat sleeve first and a
  slow trim only ever sells slow units.

Fully deterministic: pure arithmetic on the bars themselves — no clock,
no network, no files, no randomness. The same bars always produce the
same orders.

## Local grade (dev window)

From the kit directory:

```sh
node cli/makefun.mjs grade-local --kit . --bot <path-to-this-repo> --driver process
```

(Official result on the published 24h dev window: **net PnL +$8.11 USDC,
223 trades, max drawdown 2.61%**, guardrails met, two executions
reproduced byte for byte. The process driver needs `python3.13` on PATH;
with only Python 3.12 available, a `python3.13` shim pointing at the
system Python 3.12 runs the same stdlib-only code — the score is computed
by the kit's own engine, not by the interpreter version.)

## Files

- `main.py` — the bot (entrypoint; run as `python3 -P -s main.py`)
- `vendor/makefun_bars.py` — the kit's Python SDK shim, byte-for-byte
- `.makefun/owner.json` — payout wallet claim file
- `LICENSE` — MIT

## License

MIT — see [LICENSE](LICENSE).
