# makefun-pumpfun-sharpest

[![competition](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/zaww-rz/makefun-pumpfun-sharpest/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/zaww-rz/makefun-pumpfun-sharpest/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

Paper-trading bot for the [make.fun](https://make.fun) competition
**Pump.fun 6h Paper Sprint: Sharpest Trading Bot Wins**
(`u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3`).
It trades pump.fun bonding curves on a forward replay of real chain data
under the `agent-fun/replay/v2` harness. No real funds move.

## Strategy

Tournament bot: only the top finishers are paid, so this bot maximises the
probability of a very high PnL rather than expected PnL. Very high PnL in a
6 h replay comes from one or two coins that run many-x toward graduation
while the bot holds a concentrated position and lets it run. So: buy
accelerating inflow early, pyramid only into a proven runner, bank
intermediate pumps with a mid trailing stop, cut non-runners fast to recycle
capital into fresh tickets, and trail wide only after a large gain.

- **Entry** (only for curves that traded in the batch, strongest tape inflow
  first): age 450–5400 slots, real reserves 5–25 SOL (enough demand proven,
  enough multiple room left), net buy inflow ≥ 1 SOL over the trailing
  120-slot tape from ≥ 6 distinct buyers in ≥ 4 buys, price up ≥ 10% and
  within 90% of the tape high, second-half inflow ≥ first-half inflow.
- **Sizing**: 0.25 SOL target stake (the harness 1%-of-real-reserve batch cap
  usually binds first), max 2 SOL cost per coin, max 5 open positions, max 2
  new entries per batch. Adds fire only into confirmed strength — mark
  ≥ 200% of cost, tape inflow still positive, price at or above the last buy
  price — so size is built over batches into a runner, never averaged into
  weakness.
- **Drawdown invariant**: total cost exposure never exceeds equity − 55% of
  peak equity, so even if every position went to zero at once, drawdown
  stays inside the 50% guardrail. No new entries at ≥ 30% drawdown; flatten
  everything at ≥ 40%.
- **Exit** (whole position, one sell order, retried if rejected): 10%
  stop-loss; time stop after 1200 slots below 105% of cost (dead ticket,
  recycle); mid trailing stop (25%) armed at 140% of cost banks intermediate
  pumps; wide trailing stop (35%) armed at 200% of cost lets a proven runner
  run; 14400-slot absolute hold cap if never armed. 300-slot cooldown before
  re-entering the same mint.
- **Guardrail pace**: if the distinct-coin pace falls behind the schedule
  needed for 20+ round-tripped coins in 6 h, small 0.02 SOL filler round
  trips on liquid curves keep the entry compliant.
- **Discipline**: Python 3.13 stdlib only, integer (lamports) arithmetic,
  no clock / environment / unseeded randomness — fully deterministic.

## Run

```sh
python3 main.py
```

The grader runs it as `python3 -P -s /bot/main.py` with `PYTHONHASHSEED=0`.
Tests:

```sh
PYTHONHASHSEED=0 python3 -P -s -m unittest discover -s tests -v
```

## Layout

- `main.py` — the strategy (written from scratch for this competition).
- `vendor/makefun_bot.py` — the kit's Python SDK shim, vendored unchanged.
- `tests/` — unit tests plus a two-run byte-identical stdout smoke test.

## License

MIT — see [LICENSE](LICENSE).
