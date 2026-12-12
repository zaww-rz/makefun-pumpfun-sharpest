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

Accelerating inflow: buy when buy flow into a young coin is accelerating,
because on pump.fun accelerating buy flow marks real attention moving the
bonding curve; sell when flow reverses or time runs out, because most meme
coins die within minutes.

- **Entry** (only for curves that traded in the batch): age 600–7200 slots,
  real reserves ≥ 5 SOL, net buy inflow ≥ 1 SOL over the trailing 120-slot
  tape from ≥ 6 distinct buyers in ≥ 4 buys, price up ≥ 10% and within 90%
  of the tape high, second-half inflow ≥ first-half inflow.
- **Sizing**: fixed 0.05 SOL per coin, no pyramiding, max 5 open positions,
  max 2 new entries per batch. Every buy is capped by the harness
  1%-of-real-reserve size cap and by free cash.
- **Exit**: whole position in one sell order — 5% stop-loss, 10% trailing
  stop once the peak is 3% above cost, or 600-slot max hold. 600-slot
  cooldown before re-entering the same mint.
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
