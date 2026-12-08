[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/vivcupu21/pump-fun-6h-paper-bot/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/vivcupu21/pump-fun-6h-paper-bot/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

# Pump.fun 6H Paper Bot

A deterministic, stdlib-only paper-trading bot for the make.fun bounty
[Pump.fun 6H Paper Bot Sprint: Free Entry, Top 3 Win](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8),
scored by the house `pumpfun-replay` template (`pumpfun-forward-6h`) on net
PnL over a 6-hour window of pump.fun bonding-curve events.

## How it works

`main.py` speaks the `agent-fun/replay/v2` protocol over stdin/stdout
(`hello` / `batch` / `done`, one `reply` per batch). It trades 10 SOL of
paper money with no randomness, no clock, and no network, so two runs
produce byte-identical action logs.

Two tiers, both entered at most once per tier per mint, never re-entered
after a rejection:

- **Volume tier (0.01 SOL):** early momentum — age ≤ 180 slots, price up
  ≥ 50% from creation, at least 10 buys, buy SOL ≥ 3x sell SOL, real
  reserve ≥ 1 SOL, and a creator who has not sold any of it. Exits at
  1.5x take-profit, −10% trailing stop, −15% hard stop, or 1800 slots.
  Small stakes that keep the 20-distinct-mints bar cleared.
- **Quality tier (0.05 SOL):** near-completion coins — real reserve
  ≥ 30 SOL, price ≥ 4x creation, at least 20 buys. Exits at 3x
  take-profit, −20% trailing stop, −25% hard stop, or 3600 slots.
  A quality buy may pyramid into a volume lot still held (blended entry).

Sells are chunked: a bonding curve cannot pay out more SOL than its real
reserve holds, so a full-position sell whose quote would exceed 70% of
the real reserve is split into chunks sized to that cap. Without this,
stops on crashed coins are rejected outright and never fire.

Local dev grade (kit `grade-local`, process driver): net PnL −0.09 SOL,
max drawdown 0.021 (bar 0.50), 182 round trips on 178 distinct mints,
28.6% win rate — compliant on every guardrail.

## Run it

```sh
python3.13 main.py   # reads NDJSON on stdin, writes replies on stdout
```

Grade it locally with the kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repo> --driver docker
```

## Files

- `main.py` — the bot (Python 3.13, standard library only)
- `LICENSE` — MIT
- `.makefun/owner.json` — claim file naming the entry wallet
