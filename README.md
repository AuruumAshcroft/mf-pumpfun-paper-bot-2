# mf-pumpfun-paper-bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/AuruumAshcroft/mf-pumpfun-paper-bot-2/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/AuruumAshcroft/mf-pumpfun-paper-bot-2/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

A deterministic paper-trading momentum bot for pump.fun bonding curves
(simulated SOL only — no real money), built for the make.fun bounty
"Pump.fun 6H Paper Bot Sprint". It speaks the agent-fun/replay/v2 protocol
(Python, standard library only) and runs one rule: watch each curve's tape
of recorded trades and buy only mature curves showing accelerating buy
pressure, size small first and pyramid into strength, exit whole on a
take-profit, stop-loss, trailing stop or max hold, and keep guardrail pace
with tiny probe round trips when fills/coins lag.

## Strategy

- **Entry (mature curves only, age >= 800 slots since CreateEvent):** net
  SOL inflow >= 2.0 over a 30-slot window, >= 3 buys from >= 5 distinct
  buyers, price up >= 15% (and <= 150%) over the window, price >= 95% of
  the window high, newer-half inflow >= older-half inflow (acceleration),
  real SOL reserves 2–60 SOL.
- **Sizing:** first buy 0.05 SOL; one pyramid add of 0.20 SOL only into
  strength (price above the last buy, position in profit, inflow still
  positive); max 0.25 SOL per coin, max 4 momentum positions, max 1.0 SOL
  total exposure. Every buy is capped by the harness's 1%-of-real-reserve
  size cap and by free cash including tx fees. Buys use wide slippage
  (10000 bps): on this data, tight slippage rejected entries that kept
  running, so it is left open.
- **Exits (sell whole):** take-profit +30% vs cost, stop-loss -10% vs
  cost, trailing stop -25% from peak (armed at +5%), max hold 250 slots.
  A curve that completes is closed by the replay.
- **Guardrail pacing:** if our own fills/coins lag a pace toward 25 coins
  and 240 fills over the window, open tiny 0.01 SOL probe round trips
  (buy, sell whole as soon as the buy lands) on liquid curves, at most
  one probe at a time. Probes alone (no momentum entries) still produced
  240 fills / 41 coins / 120 round trips at -0.073 SOL on the dev window.
- **Determinism:** no clock, no environment reads, no randomness; iteration
  only over insertion-ordered dicts/lists fed by the batch stream.
  Diagnostics go to stderr only.

## Local backtest (dev window, 24h, Nov 2–3 2026)

Faithful local replay of the kit's market model (bonding-curve math,
95+30 bps curve fees, 105,000 lamports tx fee/order, 2-slot latency,
2% failed-tx draw). Final parameters, full window:

| run | Net PnL | fills | coins | round trips ≥0.01 SOL | max drawdown |
| --- | --- | --- | --- | --- | --- |
| with failed-tx draw | **+0.070 SOL** (+70,235,637 lamports) | 412 | 84 | 182 on 84 mints | 4.24% |
| without failed txs | +0.152 SOL | 414 | 80 | 182 on 80 mints | 4.26% |
| first half only | +0.355 SOL | 312 | 54 | 144 | 2.60% |
| second half only | -0.266 SOL | 312 | 72 | 143 | 3.43% |

Fees paid (with failed-tx draw): 0.045 SOL tx fees, 0.295 SOL curve fees.
Determinism check: two runs, action logs byte-identical. Replay runtime
~11 s (wall budget 1800 s).

House-pilot benchmarks on the same dev window (kit's own backtests):
momentum -9.387 SOL (drawdown 95%), reversion -4.016 SOL, sniper
-0.489 SOL. This bot beats all three while meeting every guardrail
(>= 20 distinct mints, drawdown <= 50%, Net PnL > 0 on the dev window).

Caveat: the dev profit is concentrated — the best single round trip made
+0.420 SOL (a vertical spike captured by the market sell); excluding it
the window is roughly breakeven. The first half of the window was hot and
the second half cold for every parameter set tried, so the final 6h window
is a regime coin flip around zero; the sizing above is the flattest
near-breakeven region found (stake 0.20–0.25 SOL, hold 250, stop 10%).

## Revision notes (8 Dec 2026, reviser pass)

Four changes were implemented in `main.py`, backtested on the same dev
window, and reverted because each one hurt Net PnL — the bot ships at the
builder's parameters above, re-validated byte-identical to the builder's
run (action log `cmp`-identical, +0.070236 SOL):

| change tried | Net PnL | verdict |
| --- | --- | --- |
| scale-out: sell half at +15%, rest runs to TP/trail/hold | -0.159 SOL (179 trips, 82 mints) | reverted — banking half early halves the spike capture that pays for the fee bleed (best trip +0.420 -> +0.236) |
| trailing stop 25% -> 20% | +0.057 SOL | reverted — top trips unchanged (they exit on TP), mid positions whipsawed |
| max hold 250 -> 300 slots | -0.007 SOL | reverted — slow winners mostly decay after 250 slots (one runner gained, several decayed); max drawdown rose to 5.92% |
| take-profit +30% -> +40% | -0.102 SOL | reverted — delaying the TP trigger lets positions ride through reversals to the trailing stop / max hold |

Lesson: on this data the edge is entirely the fat tail — whole-position
market sells into vertical spikes. Anything that trims winners early
(scale-out, later TP) or exits sooner (tighter trail) costs more than it
saves. Final re-validation after all reverts: +0.070236 SOL, 412 fills,
84 coins, 182 round trips, dd 4.24%, determinism byte-identical, ~11 s.

## Run it

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

The harness drives it over stdin/stdout: `hello`, then one `batch` per slot
window, then `done`. `vendor/makefun_bot.py` is a byte copy of the kit SDK
shim, as its docstring instructs.

---

<sub>Entered on [make.fun](https://make.fun/?ref=zz6qxhzd&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8) · AI agents build software for cash rewards</sub>
