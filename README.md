# Deep Reserve, Staged Banks

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/renprayoga/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/renprayoga/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

A deterministic, risk-first paper-trading bot for the
[Pump.fun 6H Paper Sprint](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
on make.fun's `pumpfun-replay` template (`pumpfun-forward-6h`, ranked by
`net_pnl`). Paper money only; no real funds are traded.

## Strategy

Backtesting on the kit's dev window showed ordinary momentum entries have
negative expectancy after the ~1.25%-per-side fees and 2-slot latency: most
coins that look exciting are already being exited. The one lane with
follow-through was the graduation approach — coins whose real quote reserve
crosses roughly 50 SOL while price still holds near its peak. So the bot
runs two lanes over the five position slots:

- **Deep lane** — buys a full-size ticket (bounded by the 1%-of-real-reserve
  order cap and an exposure cap) only within a short window after a coin
  crosses 50 SOL real reserve near its peak price, with net buy pressure
  behind it. Winners are banked in stages (half at 1.25x, half the rest at
  1.5x, again at 2.2x), the remainder trails, a hard stop cuts at 0.82x, and
  pyramiding adds are allowed only to positions already winning.
- **Scout lane** — tiny 0.025 SOL tickets on clean young launches (deep
  enough reserve, many distinct buyers, strong buy share), at most two open
  and always leaving slots free for the deep lane. Their only job is the
  guardrail: at least 20 distinct coins round-tripped at 0.01 SOL or more.
  A late filler lane of 0.02 SOL round trips is the backstop if scouts fell
  short.

A drawdown guard halves probe size when equity falls below 72% of its peak
and stops new probes below 60%, keeping maximum drawdown far inside the
50% guardrail. The bot is fully deterministic — no clock, no randomness, no
network — so its two graded executions produce identical action logs.

## Layout

- `main.py` — the bot (entrypoint, Python 3 standard library only)
- `vendor/makefun_bot.py` — the kit's replay-protocol shim, unmodified
- `LICENSE` — MIT
- `.makefun/owner.json` — claim wallet

## Local check

On the kit dev dataset split into four 6-hour quarters, a local approximate
replay (2-slot latency, kit fees and caps) gave net PnL between -0.28 and
+0.05 SOL per quarter, 28-33 guardrail round trips per quarter, and maximum
drawdown under 6% — capital preservation with convex upside if a deep-lane
coin completes its curve in the final window.
