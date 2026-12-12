"""Tournament (aggressive) paper-trading bot for make.fun pump.fun replay.

Protocol: agent-fun/replay/v2. NDJSON on stdin/stdout via the vendored
``makefun_bot`` shim: read ``hello``, then one ``batch`` per slot, answer each
with exactly one ``reply`` carrying ``orders``.

Doctrine (Budi, 2026-12-12): a net-PnL sprint is a tournament — only the top
8-10 of thousands of entries are paid, so the bot maximises P(very high PnL),
not E[PnL]. Taking big risk to chase high PnL is correct here; execution must
be perfect: deterministic, guardrails never breached, exits always fire.

Economic idea (one sentence): very high PnL in a 6 h replay comes from one or
two coins that run many-x toward graduation while the bot holds a concentrated
position and lets it run, so buy accelerating inflow early with concentrated
size, pyramid ONLY into confirmed strength, cut non-runners fast to recycle
capital into fresh tickets, and trail wide only after a large gain.

Strategy, in brief:
- ENTRY, per batch only for curves that traded in that batch: age
  MIN_AGE..MAX_AGE slots, real reserves >= MIN_REAL_SOL, trailing W-slot tape
  net buy inflow >= MIN_NET_SOL from >= MIN_BUYERS distinct buyers in
  >= MIN_BUYS buys, price up >= MIN_UP and within NEAR_HIGH of the tape high,
  second-half inflow at least ACCEL x first-half. Candidates are ranked by
  tape net inflow (strongest first) when position slots are scarce.
- SIZING: concentrated target stake per coin, but the harness caps each
  batch's buys on a mint at 1% of real reserves, so size is built over
  batches by pyramiding. Adds fire ONLY into confirmed strength (mark at
  least PYRAMID_MIN_MARK_PCT of cost, tape inflow still positive, price at or
  above the last buy price) — never into flat or dying curves.
- EXPOSURE INVARIANT (drawdown guardrail): total cost exposure (positions +
  pending buys) never exceeds equity - DD_FLOOR_PCT% of peak equity, so even
  if every position went to zero at once, drawdown stays under the 50%
  guardrail with margin. No new entries once drawdown reaches DD_NO_ENTRY_PCT;
  flatten everything at DD_FLATTEN_PCT as a safety valve for gap moves.
- EXIT, whole position in ONE sell order: stop-loss at -STOP_LOSS; time stop
  (held past TIME_STOP_SLOTS without reaching TIME_STOP_MIN_MARK_PCT of cost
  = dead ticket, recycle the capital); wide trailing stop armed only once the
  peak reaches TRAIL_ARM_PCT of cost (let winners run); absolute max hold for
  positions that never armed. A rejected sell is retried next batch.
- GUARDRAIL PACE: the bar needs round trips on >= 20 distinct coins in the
  6 h final. If the distinct-coin pace falls behind schedule, small filler
  round trips on liquid curves keep the entry compliant; fillers are tagged
  and exited quickly, sized so their worst-case cost is negligible.
- COOLDOWN: after an exit, the same mint is not re-entered for COOLDOWN slots.

Determinism: no clock, no environment, no unseeded random; iteration that
affects orders is sorted or insertion-ordered by event arrival. All money and
prices are integers (lamports); ratios compared by cross-multiplication.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000  # basis points per unit

# --- Parameters (lamports / slots / basis points / percent; all integers) ---
W_SLOTS = 120               # tape window, in slots
MIN_AGE_SLOTS = 450         # youngest curve we will enter (~1 min: rug zone)
MAX_AGE_SLOTS = 5400        # oldest curve we will enter (~19 min)
MIN_REAL_SOL_LAMPORTS = 5 * SOL
MAX_REAL_SOL_LAMPORTS = 25 * SOL  # beyond this, multiple room is too thin
MIN_NET_SOL_LAMPORTS = 1 * SOL        # net inflow over the tape
MIN_BUYERS = 6
MIN_BUYS = 4
MIN_UP_BPS = 1000           # price rise over the window, >= 10%
NEAR_HIGH_BPS = 9000        # price >= 90% of the window high
ACCEL_PCT = 100             # 2nd-half net inflow >= ACCEL% of 1st-half net
STAKE_LAMPORTS = SOL // 4             # target stake (0.25 SOL; cap usually binds)
MAX_POS_LAMPORTS = 2 * SOL            # max cost per coin, pyramiding included
MAX_EXPOSURE_LAMPORTS = 5 * SOL       # hard cap; the DD invariant usually binds first
MIN_BUY_LAMPORTS = SOL // 100         # guardrail round-trip floor (0.01 SOL)
PYRAMID_MIN_MARK_PCT = 200  # add only when mark >= 200% of cost (confirmed runner)
STOP_LOSS_BPS = 1000        # sell when mark < cost * (1 - 10%)
TRAIL_BPS = 3500            # wide trail once proven: mark < peak * (1 - 35%)
TRAIL_ARM_PCT = 200         # wide trail + pyramiding arm at peak >= 200% of cost
TRAIL_MID_BPS = 2500        # mid trail for intermediate pumps: peak * (1 - 25%)
TRAIL_MID_ARM_PCT = 140     # mid trail arms at peak >= 140% of cost
TIME_STOP_SLOTS = 1200      # dead-ticket horizon (~4 min)
TIME_STOP_MIN_MARK_PCT = 105  # ...unless mark >= 105% of cost by then
MAX_HOLD_SLOTS = 14400      # absolute hold cap (~51 min) if never armed
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 5000    # tolerance only gates acceptance; exit must fire
FLATTEN_SLIPPAGE_BPS = 5000
COOLDOWN_SLOTS = 300
MAX_NEW_PER_BATCH = 2
# Drawdown guardrail defence (guardrail: max drawdown <= 50%):
DD_FLOOR_PCT = 55           # exposure <= equity - 55% of peak equity, always
DD_NO_ENTRY_PCT = 30        # no new entries at/after 30% drawdown
DD_FLATTEN_PCT = 40         # flatten everything at/after 40% drawdown
# Guardrail pace filler (>= 20 distinct coins round-tripped in the 6 h final):
FILLER_LAMPORTS = SOL // 50           # 0.02 SOL filler round trips
FILLER_MIN_REAL_LAMPORTS = 15 * SOL   # only on liquid curves (easy exit)
FILLER_HOLD_SLOTS = 15                # exit filler once held this long
PACE_TARGET_COINS = 22                # 20 required + buffer for miscounts
# (elapsed slots since first batch, min distinct coins held-or-done by then)
PACE_SCHEDULE = ((8000, 4), (16000, 8), (24000, 12), (32000, 16),
                 (40000, 19), (46000, 21), (50000, 22))  # 6 h ~= 54k slots


class Tape:
    """One curve's trailing tape: trades inside the W-slot window only."""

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


class TournamentBot:
    """Aggressive tournament strategy; one instance per run."""

    def __init__(self):
        self.tapes = {}        # mint -> Tape
        self.pos = {}          # mint -> Pos
        self.cooldown = {}     # mint -> slot until which re-entry is banned
        self.exit_pending = set()  # mints with a sell sent, fill unconfirmed
        self.first_slot = None
        self.peak_equity = 0
        self.held_ever = set()     # mints ever seen held (guardrail pace)
        self.filler = {}           # mint -> slot the filler buy was sent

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

    def _mark(self, state, mint, holding):
        """Mark-to-market of a holding in lamports; cost if reserves unknown."""
        curve = state.curves.get(mint)
        if (curve is None or curve.virtual_token_reserves <= 0
                or curve.virtual_quote_reserves <= 0):
            return holding.cost_lamports
        return (holding.token_amount * curve.virtual_quote_reserves
                // curve.virtual_token_reserves)

    # -- main callback ------------------------------------------------------
    def on_batch(self, state, batch):
        now = state.slot
        if self.first_slot is None:
            self.first_slot = now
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
                self.filler.pop(mint, None)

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
                self.filler.pop(mint, None)
            elif "sell" not in pending_sides.get(mint, ()):
                # Sell was rejected: position still held, retry next batch.
                self.exit_pending.discard(mint)

        # Guardrail pace bookkeeping: distinct coins ever held.
        for mint in state.positions:
            self.held_ever.add(mint)
        # Drop stale filler tags (buy never filled into a position).
        for mint in sorted(self.filler):
            if mint not in state.positions and "buy" not in pending_sides.get(mint, ()):
                if now - self.filler[mint] > 50:
                    del self.filler[mint]

        # 3. Equity, peak, drawdown, exposure room (the DD invariant).
        equity = state.cash
        invested_total = 0
        for mint, holding in state.positions.items():
            equity += self._mark(state, mint, holding)
            invested_total += holding.cost_lamports
        for pending in state.pending.values():
            if pending.order["side"] == "buy":
                invested_total += int(pending.order["quote_lamports"])
        if equity > self.peak_equity:
            self.peak_equity = equity
        peak = self.peak_equity
        # drawdown_pct = 100 * (peak - equity) / peak, compared cross-multiplied.
        dd_num = (peak - equity) * 100 if peak > 0 else 0
        flatten = peak > 0 and dd_num >= DD_FLATTEN_PCT * peak
        no_entry = peak > 0 and dd_num >= DD_NO_ENTRY_PCT * peak
        # Exposure room under the invariant: equity - DD_FLOOR_PCT% of peak.
        room = equity - DD_FLOOR_PCT * peak // 100 - invested_total
        room = min(room, MAX_EXPOSURE_LAMPORTS - invested_total)

        # 4. Exits: flatten valve, filler exit, stop-loss, time stop,
        #    wide trailing once armed, absolute max hold. Whole position,
        #    one order; rejected sells retry next batch via exit_pending.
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
            mark = self._mark(state, mint, holding)
            cost = holding.cost_lamports
            track = self.pos.get(mint)
            if track is None:
                track = self.pos[mint] = Pos(
                    now, mark, curve.virtual_quote_reserves,
                    curve.virtual_token_reserves)
            if mark > track.peak:
                track.peak = mark
            sell = False
            slippage = SELL_SLIPPAGE_BPS
            if flatten:
                sell = True
                slippage = FLATTEN_SLIPPAGE_BPS
            elif mint in self.filler and now - self.filler[mint] >= FILLER_HOLD_SLOTS:
                sell = True  # filler round trip done; recycle the slot
            elif mark * BPS < cost * (BPS - STOP_LOSS_BPS):
                sell = True  # stop-loss: cut the loser, keep the ticket cheap
            elif (track.peak * 100 >= cost * TRAIL_ARM_PCT
                    and mark * BPS < track.peak * (BPS - TRAIL_BPS)):
                sell = True  # wide trailing stop on a proven runner
            elif (track.peak * 100 >= cost * TRAIL_MID_ARM_PCT
                    and mark * BPS < track.peak * (BPS - TRAIL_MID_BPS)):
                sell = True  # mid trailing stop banks intermediate pumps
            elif (now - track.entry_slot >= TIME_STOP_SLOTS
                    and mark * 100 < cost * TIME_STOP_MIN_MARK_PCT):
                sell = True  # dead ticket: recycle capital into a fresh one
            elif (now - track.entry_slot >= MAX_HOLD_SLOTS
                    and track.peak * 100 < cost * TRAIL_ARM_PCT):
                sell = True  # absolute hold cap for never-armed positions
            if sell and free >= tx:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": slippage})
                free -= tx
                self.exit_pending.add(mint)
                self.cooldown[mint] = now + COOLDOWN_SLOTS

        if flatten:
            return orders  # safety valve: no buys of any kind this batch

        # 5. Pyramids: add ONLY into confirmed strength. Size is built over
        #    batches because each batch's buys share the 1%-of-reserve cap.
        for mint in sorted(state.positions):
            if len(orders) >= max_orders:
                break
            if mint in self.exit_pending or mint in self.filler:
                continue
            if pending_sides.get(mint):
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            holding = state.positions[mint]
            if holding.cost_lamports >= MAX_POS_LAMPORTS:
                continue
            mark = self._mark(state, mint, holding)
            if mark * 100 < holding.cost_lamports * PYRAMID_MIN_MARK_PCT:
                continue  # not confirmed strength: never average into weakness
            tape = self.tapes.get(mint)
            if tape is None:
                continue
            self._prune(tape, now)
            if tape.net_sum <= 0:
                continue  # inflow must still be positive
            track = self.pos.get(mint)
            if track is None:
                continue
            if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
                continue
            if not _price_ge(curve.virtual_quote_reserves,
                             curve.virtual_token_reserves,
                             track.last_vq, track.last_vt):
                continue
            amount = min(state.max_buy_lamports(mint),
                         MAX_POS_LAMPORTS - holding.cost_lamports,
                         room, free - tx)
            if amount < MIN_BUY_LAMPORTS:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            room -= amount
            track.last_vq = curve.virtual_quote_reserves
            track.last_vt = curve.virtual_token_reserves

        # 6. New entries, strongest tape inflow first, at most
        #    MAX_NEW_PER_BATCH, only for curves that traded this batch.
        slots_free = (state.hello["caps"]["max_open_positions"]
                      - state.committed_position_count())
        if not no_entry and slots_free > 0:
            candidates = []
            for mint in changed:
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
                if curve.real_quote_reserves > MAX_REAL_SOL_LAMPORTS:
                    continue  # mature curve: too little multiple room left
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
                candidates.append((-tape.net_sum, mint, vq, vt))
            candidates.sort()
            new_entries = 0
            for _neg_net, mint, vq, vt in candidates:
                if new_entries >= MAX_NEW_PER_BATCH or len(orders) >= max_orders:
                    break
                if slots_free <= 0:
                    break
                amount = min(STAKE_LAMPORTS, state.max_buy_lamports(mint),
                             room, free - tx)
                if amount < MIN_BUY_LAMPORTS:
                    continue
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                free -= amount + tx
                room -= amount
                slots_free -= 1
                new_entries += 1
                self.pos[mint] = Pos(now, 0, vq, vt)

        # 7. Guardrail pace filler: if distinct-coin pace is behind schedule,
        #    one small round trip on a liquid curve keeps the entry compliant.
        elapsed = now - self.first_slot
        pace_needed = 0
        for at_slots, need in PACE_SCHEDULE:
            if elapsed >= at_slots:
                pace_needed = need
        done_or_held = len(self.held_ever | set(state.positions))
        if (pace_needed > done_or_held and len(self.filler) < 2
                and slots_free > 0 and len(orders) < max_orders
                and room >= FILLER_LAMPORTS and free - tx >= FILLER_LAMPORTS):
            best = None  # (real reserves, mint): most liquid traded curve
            for mint in changed:
                if mint in state.positions or mint in pending_sides:
                    continue
                if mint in self.exit_pending or mint in self.held_ever:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves < FILLER_MIN_REAL_LAMPORTS:
                    continue
                if state.max_buy_lamports(mint) < FILLER_LAMPORTS:
                    continue
                cand = (curve.real_quote_reserves, mint)
                if best is None or cand > best:
                    best = cand
            if best is not None:
                mint = best[1]
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": FILLER_LAMPORTS,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                self.filler[mint] = now
                curve = state.curves[mint]
                self.pos[mint] = Pos(now, 0, curve.virtual_quote_reserves,
                                     curve.virtual_token_reserves)
        return orders


_BOT = TournamentBot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
