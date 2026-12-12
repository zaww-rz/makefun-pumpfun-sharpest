"""Accelerating-inflow paper-trading bot for make.fun pump.fun replay.

Protocol: agent-fun/replay/v2. The bot speaks NDJSON on stdin/stdout: it reads
``hello``, then one ``batch`` per slot carrying events, and answers each batch
with exactly one ``reply`` carrying its ``orders``. stdout carries replies only;
diagnostics go to stderr. The vendored ``makefun_bot`` shim owns the wire.

Economic idea (one sentence): buy when buy flow into a young coin is
accelerating, because on pump.fun accelerating buy flow marks real attention
moving the bonding curve; sell when flow reverses or time runs out, because
most meme coins die within minutes.

Strategy, in brief:
- ENTRY, evaluated per batch only for curves that traded in that batch: the
  curve must be MIN_AGE..MAX_AGE slots old, hold at least MIN_REAL_SOL of real
  SOL, and over the trailing W-slot tape show net buy inflow >= MIN_NET_SOL
  from >= MIN_BUYERS distinct buyers in >= MIN_BUYS buys, price up >= MIN_UP
  and within NEAR_HIGH of the tape high, with second-half inflow at least
  ACCEL x first-half inflow.
- SIZING: small fixed initial stake; pyramid ADD_SOL per batch while price is
  at or above the last buy price and tape inflow is still positive, up to
  MAX_POS_SOL per coin and MAX_EXPOSURE_SOL overall. Every buy is capped by
  the harness 1%-of-real-reserve size cap and by free cash. (Final config:
  MAX_POS_SOL == STAKE, so no pyramid adds fire; the pyramid code stays as a
  dead branch guarded by that equality.)
- EXIT, per position per batch, whole position in ONE sell order (each order
  pays a tx fee, so splitting never pays): stop-loss, trailing stop once the
  peak is armed, or max hold. A sell that is rejected is retried next batch.
- COOLDOWN: after an exit, the same mint is not re-entered for COOLDOWN slots.

Determinism: no clock, no environment, no unseeded random, no iteration over
sets of strings for decisions (only ``len()`` of the buyer map is used).
All money and prices are integers (lamports); ratios are compared by
cross-multiplication, never by float division. Per-event work is O(1)
amortised: each curve keeps a deque tape with running sums plus a monotone
high-price deque, and only curves that traded in a batch are evaluated.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000  # basis points per unit

# --- Parameters (lamports / slots / basis points; all integers) -------------
W_SLOTS = 120               # tape window, in slots
MIN_AGE_SLOTS = 600         # youngest curve we will enter
MAX_AGE_SLOTS = 7200        # oldest curve we will enter
MIN_REAL_SOL_LAMPORTS = 5 * SOL
MIN_NET_SOL_LAMPORTS = SOL
MIN_BUYERS = 6
MIN_BUYS = 4
MIN_UP_BPS = 1000            # price rise over the window, >= 10%
NEAR_HIGH_BPS = 9000        # price >= 90% of the window high
ACCEL_PCT = 100             # 2nd-half net inflow >= ACCEL% of 1st-half net
STAKE_LAMPORTS = SOL // 20  # initial buy per coin (0.05 SOL)
ADD_LAMPORTS = SOL // 10    # pyramid add per batch (unused: MAX_POS == STAKE)
MAX_POS_LAMPORTS = SOL // 20  # 0.05 SOL invested per coin, max (= STAKE: no adds)
MAX_EXPOSURE_LAMPORTS = 2 * SOL   # 2.0 SOL invested overall, max
MIN_BUY_LAMPORTS = SOL // 100    # guardrail round-trip floor (0.01 SOL)
STOP_LOSS_BPS = 500         # sell when mark < cost * (1 - 5%)
TRAIL_BPS = 1000            # sell when mark < peak * (1 - 10%)
TRAIL_ARM_BPS = 300         # trailing arms once peak >= cost * (1 + 3%)
MAX_HOLD_SLOTS = 600
BUY_SLIPPAGE_BPS = 1000
SELL_SLIPPAGE_BPS = 2000
COOLDOWN_SLOTS = 600
MAX_NEW_PER_BATCH = 2


class Tape:
    """One curve's trailing tape: trades inside the W-slot window only.

    ``trades`` holds (slot, signed_sol, user, vq, vt, is_buy); ``net_sum`` is
    the signed SOL flow in the window, ``buyers`` counts buys per user in the
    window, and ``high`` is a monotone deque of (slot, vq, vt) with strictly
    decreasing post-trade prices, so high[0] is the window high.
    """

    __slots__ = ("created_slot", "first_seen_slot", "trades", "net_sum",
                 "buy_count", "buyers", "high")

    def __init__(self, slot):
        self.created_slot = None
        self.first_seen_slot = slot
        self.trades = deque()
        self.net_sum = 0
        self.buy_count = 0
        self.buyers = {}
        self.high = deque()


class Pos:
    """Bookkeeping for one held position (harness state is authoritative)."""

    __slots__ = ("entry_slot", "peak", "last_vq", "last_vt")

    def __init__(self, entry_slot, peak, last_vq, last_vt):
        self.entry_slot = entry_slot
        self.peak = peak  # best mark-to-market seen, lamports
        self.last_vq = last_vq  # reserves at the last buy decision
        self.last_vt = last_vt


def _price_ge(vq_a, vt_a, vq_b, vt_b):
    """True when price a >= price b, by cross-multiplication (no floats)."""
    return vq_a * vt_b >= vq_b * vt_a


class AccelBot:
    """Stateful accelerating-inflow strategy; one instance per run."""

    def __init__(self):
        self.tapes = {}        # mint -> Tape
        self.pos = {}          # mint -> Pos
        self.cooldown = {}     # mint -> slot until which re-entry is banned
        self.exit_pending = set()  # mints with a sell sent, fill unconfirmed

    # -- tape maintenance ---------------------------------------------------
    def _prune(self, tape, now):
        cutoff = now - W_SLOTS
        trades = tape.trades
        while trades and trades[0][0] <= cutoff:
            _slot, signed, user, _vq, _vt, is_buy = trades.popleft()
            tape.net_sum -= signed
            if is_buy:
                tape.buy_count -= 1
                left = tape.buyers[user] - 1
                if left > 0:
                    tape.buyers[user] = left
                else:
                    del tape.buyers[user]
        high = tape.high
        while high and high[0][0] <= cutoff:
            high.popleft()

    def _add_trade(self, tape, slot, event):
        self._prune(tape, slot)
        is_buy = bool(event.get("is_buy"))
        amount = int(event.get("quote_amount") or event.get("sol_amount") or 0)
        signed = amount if is_buy else -amount
        vq = int(event["virtual_quote_reserves"])
        vt = int(event["virtual_token_reserves"])
        tape.trades.append((slot, signed, event.get("user") or "", vq, vt, is_buy))
        tape.net_sum += signed
        if is_buy:
            tape.buy_count += 1
            user = event.get("user") or ""
            tape.buyers[user] = tape.buyers.get(user, 0) + 1
        high = tape.high
        while high and _price_ge(vq, vt, high[-1][1], high[-1][2]):
            high.pop()
        high.append((slot, vq, vt))

    def _accel_ok(self, tape, now):
        """Second-half net inflow >= ACCEL% of first-half net inflow."""
        mid = now - W_SLOTS // 2
        first = 0
        second = 0
        for slot, signed, _user, _vq, _vt, _is_buy in tape.trades:
            if slot <= mid:
                first += signed
            else:
                second += signed
        return second * 100 >= first * ACCEL_PCT

    # -- main callback ------------------------------------------------------
    def on_batch(self, state, batch):
        now = state.slot
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        orders = []
        max_orders = state.hello["caps"]["max_orders_per_batch"]

        # 1. Fold this batch's events into the tapes; note which curves traded.
        changed = {}
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                tape = self.tapes.get(mint)
                if tape is None:
                    tape = self.tapes[mint] = Tape(now)
                tape.created_slot = int(event["slot"])
            elif kind == "TradeEvent":
                tape = self.tapes.get(mint)
                eslot = int(event.get("slot", now))
                if tape is None:
                    tape = self.tapes[mint] = Tape(eslot)
                self._add_trade(tape, eslot, event)
                changed[mint] = None
            else:  # CompleteEvent: curve dead, harness closes the position.
                self.tapes.pop(mint, None)
                self.pos.pop(mint, None)
                self.exit_pending.discard(mint)

        # Pending orders by mint, for the "don't double-send" checks.
        pending_sides = {}
        for pending in state.pending.values():
            order = pending.order
            pending_sides.setdefault(order["mint"], set()).add(order["side"])

        # 2. Confirm / clear exit attempts from earlier batches.
        for mint in sorted(self.exit_pending):
            if mint not in state.positions:
                self.exit_pending.discard(mint)
                self.pos.pop(mint, None)
            elif "sell" not in pending_sides.get(mint, ()):
                # Sell was rejected: position still held, retry next batch.
                self.exit_pending.discard(mint)

        # Total invested (positions at cost + buys in flight) for the cap.
        invested_total = 0
        for holding in state.positions.values():
            invested_total += holding.cost_lamports
        for pending in state.pending.values():
            if pending.order["side"] == "buy":
                invested_total += int(pending.order["quote_lamports"])

        # 3. Exits: stop-loss, trailing stop, max hold. Whole position, one order.
        for mint in sorted(state.positions):
            if len(orders) >= max_orders:
                break
            if mint in self.exit_pending:
                continue
            if "sell" in pending_sides.get(mint, ()):
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            holding = state.positions[mint]
            if holding.token_amount <= 0 or holding.cost_lamports <= 0:
                continue
            if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
                continue
            mark = (holding.token_amount * curve.virtual_quote_reserves
                    // curve.virtual_token_reserves)
            cost = holding.cost_lamports
            track = self.pos.get(mint)
            if track is None:
                track = self.pos[mint] = Pos(
                    now, mark, curve.virtual_quote_reserves,
                    curve.virtual_token_reserves)
            if mark > track.peak:
                track.peak = mark
            sell = False
            if mark * BPS < cost * (BPS - STOP_LOSS_BPS):
                sell = True  # stop-loss
            elif (track.peak * BPS >= cost * (BPS + TRAIL_ARM_BPS)
                    and mark * BPS < track.peak * (BPS - TRAIL_BPS)):
                sell = True  # trailing stop, armed
            elif now - track.entry_slot >= MAX_HOLD_SLOTS:
                sell = True  # max hold
            if sell and free >= tx:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                free -= tx
                self.exit_pending.add(mint)
                self.cooldown[mint] = now + COOLDOWN_SLOTS

        # 4. Pyramids: add while price >= last buy price and inflow positive.
        for mint in sorted(state.positions):
            if len(orders) >= max_orders:
                break
            if mint in self.exit_pending:
                continue
            if pending_sides.get(mint):
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            holding = state.positions[mint]
            if holding.cost_lamports >= MAX_POS_LAMPORTS:
                continue
            tape = self.tapes.get(mint)
            if tape is None:
                continue
            self._prune(tape, now)
            if tape.net_sum <= 0:
                continue
            track = self.pos.get(mint)
            if track is None:
                continue
            if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
                continue
            if not _price_ge(curve.virtual_quote_reserves,
                             curve.virtual_token_reserves,
                             track.last_vq, track.last_vt):
                continue
            amount = min(ADD_LAMPORTS,
                         MAX_POS_LAMPORTS - holding.cost_lamports,
                         state.max_buy_lamports(mint),
                         free - tx)
            if amount < MIN_BUY_LAMPORTS:
                continue
            if invested_total + amount > MAX_EXPOSURE_LAMPORTS:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            invested_total += amount
            track.last_vq = curve.virtual_quote_reserves
            track.last_vt = curve.virtual_token_reserves

        # 5. New entries, at most MAX_NEW_PER_BATCH, only for curves that traded.
        slots_free = (state.hello["caps"]["max_open_positions"]
                      - state.committed_position_count())
        new_entries = 0
        for mint in changed:
            if new_entries >= MAX_NEW_PER_BATCH or len(orders) >= max_orders:
                break
            if slots_free <= 0:
                break
            if mint in state.positions or mint in pending_sides:
                continue
            if mint in self.exit_pending:
                continue
            if self.cooldown.get(mint, -1) > now:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            tape = self.tapes.get(mint)
            if tape is None:
                continue
            self._prune(tape, now)
            created = (tape.created_slot if tape.created_slot is not None
                       else tape.first_seen_slot)
            age = now - created
            if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
                continue
            if curve.real_quote_reserves < MIN_REAL_SOL_LAMPORTS:
                continue
            if tape.net_sum < MIN_NET_SOL_LAMPORTS:
                continue
            if tape.buy_count < MIN_BUYS:
                continue
            if len(tape.buyers) < MIN_BUYERS:
                continue
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
            if vq <= 0 or vt <= 0 or not tape.trades:
                continue
            open_vq, open_vt = tape.trades[0][3], tape.trades[0][4]
            if vq * open_vt * BPS < open_vq * vt * (BPS + MIN_UP_BPS):
                continue  # price has not risen enough over the window
            if tape.high:
                hvq, hvt = tape.high[0][1], tape.high[0][2]
                if vq * hvt * BPS < hvq * vt * NEAR_HIGH_BPS:
                    continue  # too far below the window high
            if not self._accel_ok(tape, now):
                continue  # inflow is not accelerating
            amount = min(STAKE_LAMPORTS, state.max_buy_lamports(mint),
                         free - tx)
            if amount < MIN_BUY_LAMPORTS:
                continue
            if invested_total + amount > MAX_EXPOSURE_LAMPORTS:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            invested_total += amount
            slots_free -= 1
            new_entries += 1
            self.pos[mint] = Pos(now, 0, vq, vt)
        return orders


_BOT = AccelBot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
