# Pump.fun 6H Paper Sprint (Dec 15)

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/quintana111/pump-fun-6h-paper-sprint-dec-15/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/quintana111/pump-fun-6h-paper-sprint-dec-15/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

Deterministic paper-trading bot for the make.fun competition
**Pump.fun 6H Paper Sprint (Dec 15)**. It trades 10 SOL of paper money
on a 6-hour replay of pump.fun bonding-curve events. Python 3.13,
standard library only, no network, no randomness, no wall clock.

## Strategy: selective momentum

Instead of spraying tiny trades (per-transaction fees eat them alive),
the bot waits for a clear signal and sizes each position at ~0.8 SOL:

- **Enter** only young mints (within ~20,000 slots of creation) that have
  risen at least **+15%** from the first price seen (and no more than
  **+80%**, so it never chases a top), with at least 6 observed trades
  and recent flow dominated by buys: buy-side SOL at least **2x**
  sell-side SOL over the last 25 trades, with at least 0.1 SOL of buys.
  One shot per mint; at most 3 new entries per batch; entries stop late
  in the window so positions can plausibly close before the replay ends.
- **Size** each buy at ~0.8 SOL, capped at 1% of the mint's real reserves
  (the harness cap) and at least 0.1 SOL, so the ~125 bps of trade fees
  plus the fixed per-transaction fee stay a small share of the trade.
- **Exit** on take-profit **+20%**, stop-loss **-10%**, a trailing stop
  that arms at +12% and sells after an 8-point give-back from the peak,
  or a stale-position exit after ~6,000 slots. Completed curves are
  closed by the harness itself, so no manual sell is sent for them.
- **Targets** roughly 25-60 distinct mints over the window: comfortably
  above the 20-mint guardrail, but selective, not spray-and-pray.

Everything is integer math on the replayed event stream (first price,
recent buy/sell SOL, entry price, peak PnL per mint). The bot is fully
deterministic: two runs produce byte-identical action logs.

## Files

- `main.py` — the bot (entrypoint, run as `python3 -P -s main.py`)
- `vendor/makefun_bot.py` — the kit's `agent-fun/replay/v2` shim,
  vendored unchanged from the competition kit
