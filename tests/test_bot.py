"""Unit + smoke tests for the tournament (aggressive) bot (stdlib unittest only).

Run:  PYTHONHASHSEED=0 python3 -P -s -m unittest discover -s tests -v
from the repository root. The smoke test runs main.py as a subprocess on a
small synthetic NDJSON fixture twice and requires byte-identical stdout.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "vendor"))

import makefun_bot as sdk  # noqa: E402
import main as botmod  # noqa: E402

SOL = sdk.LAMPORTS_PER_SOL
VQ0 = 30_000_000_000
VT0 = 1_073_000_000_000_000
RT0 = 793_100_000_000_000
CLIENT_ID_RE = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,63}$")

# The logic tests below were designed around these parameter values; pin them
# on the imported module so the suite stays green when shipped tuning changes.
# The shipped tuning itself is pinned separately by TestConfig (read from the
# file, not the monkeypatched module).
_TEST_PARAMS = {
    "W_SLOTS": 120, "MIN_AGE_SLOTS": 600, "MAX_AGE_SLOTS": 7200,
    "MIN_REAL_SOL_LAMPORTS": 2 * SOL, "MIN_NET_SOL_LAMPORTS": SOL // 2,
    "MIN_BUYERS": 4, "MIN_BUYS": 4, "MIN_UP_BPS": 500,
    "NEAR_HIGH_BPS": 9000, "ACCEL_PCT": 100,
    "STAKE_LAMPORTS": SOL // 10, "ADD_LAMPORTS": SOL // 10,
    "MAX_POS_LAMPORTS": 2 * SOL // 5, "MAX_EXPOSURE_LAMPORTS": 2 * SOL,
    "MIN_BUY_LAMPORTS": SOL // 100, "STOP_LOSS_BPS": 1000,
    "TRAIL_BPS": 2000, "TRAIL_ARM_PCT": 130, "TRAIL_MID_BPS": 2500,
    "TRAIL_MID_ARM_PCT": 140, "MAX_REAL_SOL_LAMPORTS": 25 * SOL, "MAX_HOLD_SLOTS": 1800,
    "PYRAMID_MIN_MARK_PCT": 200, "TIME_STOP_SLOTS": 1500,
    "TIME_STOP_MIN_MARK_PCT": 105, "DD_FLOOR_PCT": 55,
    "DD_NO_ENTRY_PCT": 30, "DD_FLATTEN_PCT": 40,
    "FLATTEN_SLIPPAGE_BPS": 5000, "FILLER_LAMPORTS": SOL // 50,
    "FILLER_MIN_REAL_LAMPORTS": 15 * SOL, "FILLER_HOLD_SLOTS": 15,
    "BUY_SLIPPAGE_BPS": 1000, "SELL_SLIPPAGE_BPS": 2000,
    "COOLDOWN_SLOTS": 600, "MAX_NEW_PER_BATCH": 2,
}
for _k, _v in _TEST_PARAMS.items():
    setattr(botmod, _k, _v)


def shipped_params():
    """Parameter values as written in main.py (the shipped tuning)."""
    import ast
    tree = ast.parse(open(os.path.join(REPO, "main.py")).read())
    out = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            try:
                out[node.targets[0].id] = eval(
                    compile(ast.Expression(node.value), "main.py", "eval"),
                    {"SOL": SOL, "BPS": 10_000})
            except NameError:
                pass  # e.g. SOL = makefun_bot.LAMPORTS_PER_SOL: not a param
    return out


def mint(label):
    """A valid-looking base58 address for a short label."""
    return (label + "x" * 44)[:44]


def user(label):
    return (label + "y" * 44)[:44]


def hello_msg():
    return {
        "type": "hello",
        "protocol": sdk.PROTOCOL,
        "seed": "42",
        "universe": {"program": sdk.PUMP_PROGRAM_ID, "quote": "SOL"},
        "capital": {"lamports": str(10 * SOL)},
        "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
                 "max_orders_per_batch": 16, "shorts": False, "leverage": False},
        "latency_slots": 2,
        "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                 "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
                 "failed_tx_bps": 200},
    }


def account(cash=10 * SOL, positions=()):
    return {"cash_lamports": str(cash),
            "positions": [{"mint": m, "token_amount": str(t), "cost_lamports": str(c)}
                          for m, t, c in positions]}


def batch_msg(seq, slot, events=(), marks=(), fills=(), acct=None):
    return {"type": "batch", "seq": seq, "slot": slot, "events": list(events),
            "marks": list(marks), "fills": list(fills),
            "account": acct if acct is not None else account()}


def create(m, slot):
    return {"event": "CreateEvent", "mint": m, "slot": slot,
            "virtual_token_reserves": str(VT0),
            "virtual_quote_reserves": str(VQ0),
            "virtual_sol_reserves": str(VQ0),
            "real_token_reserves": str(RT0)}


def trade(m, slot, vq, is_buy, who, quote):
    """A TradeEvent at post-trade virtual quote reserves vq (constant product)."""
    vt = VQ0 * VT0 // vq
    real_q = max(vq - VQ0, 0)
    return {"event": "TradeEvent", "mint": m, "slot": slot,
            "sol_amount": str(quote), "quote_amount": str(quote),
            "token_amount": "1000000000", "is_buy": is_buy, "user": who,
            "virtual_token_reserves": str(vt),
            "virtual_quote_reserves": str(vq),
            "virtual_sol_reserves": str(vq),
            "real_token_reserves": str(vt - (VT0 - RT0)),
            "real_quote_reserves": str(real_q),
            "real_sol_reserves": str(real_q),
            "fee_basis_points": "95", "creator_fee_basis_points": "30"}


def mark(m, slot, vq):
    vt = VQ0 * VT0 // vq
    return {"mint": m, "slot": slot,
            "virtual_token_reserves": str(vt),
            "virtual_quote_reserves": str(vq),
            "real_token_reserves": str(vt - (VT0 - RT0)),
            "real_quote_reserves": str(max(vq - VQ0, 0))}


def drive(bot, batches):
    """Feed batches through a fresh BotState; return orders per batch."""
    state = sdk.BotState(hello_msg())
    out = []
    for b in batches:
        state.apply_batch(b)
        out.append(state.to_orders(bot.on_batch(state, b)))
    return out


def entry_scenario(m):
    """Batches for a coin whose inflow accelerates and price rises ~8%.

    Create at slot 1000; buys at 1610..1700 from 4 distinct buyers, net
    0.75 SOL, second-half inflow 0.55 SOL vs first-half 0.20 SOL.
    Entry may only fire on the last batch (slot 1700): at 1680 the price
    rise is only ~3.9% (below the 5% gate) and real reserves are 1.6 SOL
    (below the 2 SOL gate). Note price = vq/vt with vt = K/vq, so price
    moves as the SQUARE of the vq ratio.
    """
    return [
        batch_msg(0, 1000, [create(m, 1000)]),
        batch_msg(1, 1610, [trade(m, 1610, 31_000_000_000, True, user("A"), 100_000_000)]),
        batch_msg(2, 1630, [trade(m, 1630, 31_200_000_000, True, user("B"), 100_000_000)]),
        batch_msg(3, 1650, [trade(m, 1650, 31_400_000_000, True, user("C"), 150_000_000)]),
        batch_msg(4, 1680, [trade(m, 1680, 31_600_000_000, True, user("D"), 200_000_000)]),
        batch_msg(5, 1700, [trade(m, 1700, 32_200_000_000, True, user("A"), 200_000_000)]),
    ]


class TestConfig(unittest.TestCase):
    def test_shipped_params_are_aggressive_a3(self):
        """Pin the aggressive tournament config (A3) so drift fails loudly."""
        p = shipped_params()
        self.assertEqual(p["STAKE_LAMPORTS"], 250_000_000)
        self.assertEqual(p["MAX_POS_LAMPORTS"], 2_000_000_000)
        self.assertEqual(p["MIN_REAL_SOL_LAMPORTS"], 5_000_000_000)
        self.assertEqual(p["MIN_NET_SOL_LAMPORTS"], 1_000_000_000)
        self.assertEqual(p["MIN_BUYERS"], 6)
        self.assertEqual(p["MIN_UP_BPS"], 1000)
        self.assertEqual(p["STOP_LOSS_BPS"], 1000)
        self.assertEqual(p["TRAIL_BPS"], 3500)
        self.assertEqual(p["TRAIL_ARM_PCT"], 200)
        self.assertEqual(p["PYRAMID_MIN_MARK_PCT"], 200)
        self.assertEqual(p["DD_FLOOR_PCT"], 55)
        self.assertEqual(p["DD_FLATTEN_PCT"], 40)
        self.assertEqual(p["MAX_HOLD_SLOTS"], 14400)


class TestEntry(unittest.TestCase):
    def test_entry_fires_only_when_all_gates_pass(self):
        m = mint("M1")
        orders = drive(botmod.TournamentBot(), entry_scenario(m))
        for i in range(5):
            self.assertEqual(orders[i], [], f"batch {i} must not buy")
        self.assertEqual(len(orders[5]), 1)
        buy = orders[5][0]
        self.assertEqual(buy["side"], "buy")
        self.assertEqual(buy["mint"], m)
        # capped by 1% of 2.2 SOL real reserves = 0.022 SOL, below the 0.10 stake
        self.assertEqual(buy["quote_lamports"], "22000000")
        self.assertEqual(buy["max_slippage_bps"], 1000)

    def test_entry_blocked_when_too_young(self):
        m = mint("M2")
        batches = entry_scenario(m)
        batches[0] = batch_msg(0, 1500, [create(m, 1500)])  # age 200 at 1700
        orders = drive(botmod.TournamentBot(), batches)
        self.assertEqual([o for per in orders for o in per], [])

    def test_entry_blocked_when_inflow_not_accelerating(self):
        m = mint("M3")
        bot = botmod.TournamentBot()
        batches = [
            batch_msg(0, 1000, [create(m, 1000)]),
            # heavy first half (0.6 SOL), light second half (0.15 SOL)
            batch_msg(1, 1610, [trade(m, 1610, 31_000_000_000, True, user("A"), 300_000_000)]),
            batch_msg(2, 1630, [trade(m, 1630, 31_200_000_000, True, user("B"), 300_000_000)]),
            batch_msg(3, 1650, [trade(m, 1650, 31_400_000_000, True, user("C"), 50_000_000)]),
            batch_msg(4, 1680, [trade(m, 1680, 31_600_000_000, True, user("D"), 50_000_000)]),
            batch_msg(5, 1700, [trade(m, 1700, 32_200_000_000, True, user("A"), 50_000_000)]),
        ]
        orders = drive(bot, batches)
        self.assertEqual([o for per in orders for o in per], [])

    def test_cooldown_blocks_reentry(self):
        m = mint("M4")
        bot = botmod.TournamentBot()
        bot.cooldown[m] = 1700 + 600  # exited at slot 1700
        orders = drive(bot, entry_scenario(m))
        self.assertEqual([o for per in orders for o in per], [])


class TestExits(unittest.TestCase):
    def test_stop_loss_sells_whole_position(self):
        m = mint("M5")
        bot = botmod.TournamentBot()
        tokens = 1_000_000_000_000
        batches = [
            batch_msg(0, 1000, [create(m, 1000)]),
            batch_msg(1, 1100, [trade(m, 1100, 30_000_000_000, True, user("A"), 10_000_000)],
                      acct=account(positions=[(m, tokens, 30_000_000)])),
            # price -20%: mark ~17.9M < cost 30M * 0.9 -> stop-loss
            batch_msg(2, 1101, [trade(m, 1101, 24_000_000_000, False, user("B"), 10_000_000)],
                      acct=account(positions=[(m, tokens, 30_000_000)])),
        ]
        orders = drive(bot, batches)
        self.assertEqual(len(orders[2]), 1)
        sell = orders[2][0]
        self.assertEqual(sell["side"], "sell")
        self.assertEqual(sell["token_amount"], str(tokens))
        self.assertEqual(sell["max_slippage_bps"], 2000)
        self.assertIn(m, bot.cooldown)

    def test_trailing_stop_only_after_arm(self):
        m = mint("M6")
        bot = botmod.TournamentBot()
        tokens = 4_000_000_000_000
        cost = 100_000_000
        batches = [
            batch_msg(0, 1000, [create(m, 1000)]),
            # mark ~131.2M: peak arms (>= cost * 1.05), no exit
            batch_msg(1, 1100, [], [mark(m, 1100, 32_500_000_000)],
                      acct=account(positions=[(m, tokens, cost)])),
            # mark ~97.4M: below peak * 0.8 (~105M) but above cost * 0.9 (90M)
            batch_msg(2, 1101, [], [mark(m, 1101, 28_000_000_000)],
                      acct=account(positions=[(m, tokens, cost)])),
        ]
        orders = drive(bot, batches)
        self.assertEqual(orders[1], [])
        self.assertEqual(len(orders[2]), 1)
        self.assertEqual(orders[2][0]["side"], "sell")

    def test_max_hold_sells_flat_position(self):
        m = mint("M7")
        bot = botmod.TournamentBot()
        tokens = 4_000_000_000_000
        cost = 100_000_000
        batches = [
            batch_msg(0, 1000, [create(m, 1000)]),
            batch_msg(1, 2000, [], [mark(m, 2000, 30_000_000_000)],
                      acct=account(positions=[(m, tokens, cost)])),
            batch_msg(2, 3800, [], [mark(m, 3800, 30_000_000_000)],
                      acct=account(positions=[(m, tokens, cost)])),
        ]
        orders = drive(bot, batches)
        self.assertEqual(orders[1], [])
        self.assertEqual(len(orders[2]), 1)
        self.assertEqual(orders[2][0]["side"], "sell")


class TestPyramid(unittest.TestCase):
    def test_pyramid_adds_when_price_up_and_inflow_positive(self):
        m = mint("M8")
        bot = botmod.TournamentBot()
        tokens = 4_000_000_000_000
        cost = 100_000_000
        batches = [
            batch_msg(0, 1000, [create(m, 1000)]),
            batch_msg(1, 1100, [trade(m, 1100, 42_000_000_000, True, user("A"), 200_000_000)],
                      acct=account(positions=[(m, tokens, cost)])),
        ]
        orders = drive(bot, batches)
        self.assertEqual(len(orders[1]), 1)
        self.assertEqual(orders[1][0]["side"], "buy")
        # mark ~219M >= 200% of cost: confirmed runner. 1% of 12 SOL real
        # reserves caps the add at 0.12 SOL.
        self.assertEqual(orders[1][0]["quote_lamports"], "120000000")


class TestDrawdownGuard(unittest.TestCase):
    def test_no_new_entries_in_drawdown(self):
        m = mint("D1")
        bot = botmod.TournamentBot()
        bot.peak_equity = 10 * SOL
        batches = entry_scenario(m)
        for b in batches:  # equity 6.5 SOL vs peak 10 -> DD 35% >= 30%
            b["account"] = account(cash=13 * SOL // 2)
        orders = drive(bot, batches)
        self.assertEqual([o for per in orders for o in per], [])

    def test_flatten_at_deep_drawdown(self):
        m = mint("D2")
        bot = botmod.TournamentBot()
        bot.peak_equity = 10 * SOL
        tokens = 4_000_000_000_000
        # cash 5.4 SOL + mark ~0.112 SOL -> equity ~5.51, DD ~45% >= 40%
        batches = [
            batch_msg(0, 1000, [create(m, 1000)],
                      acct=account(cash=54 * SOL // 10,
                                   positions=[(m, tokens, 100_000_000)])),
            batch_msg(1, 1100, [], [mark(m, 1100, 30_000_000_000)],
                      acct=account(cash=54 * SOL // 10,
                                   positions=[(m, tokens, 100_000_000)])),
        ]
        orders = drive(bot, batches)
        # Synthetic drive never applies fills, so the position persists and
        # the flatten sell repeats; assert the first batch's sell.
        self.assertEqual(len(orders[0]), 1)
        self.assertEqual(orders[0][0]["side"], "sell")
        self.assertEqual(orders[0][0]["max_slippage_bps"], 5000)  # flatten

    def test_exposure_invariant_caps_buy(self):
        # Equity 10, peak 10 -> room = 10 - 5.5 - invested. With 4.45 SOL
        # already invested, a new buy may spend at most 0.05 SOL.
        m = mint("D3")
        other = mint("D4")
        bot = botmod.TournamentBot()
        batches = entry_scenario(m)
        held = [(other, 4_000_000_000_000, 445 * SOL // 100)]
        for b in batches:
            b["account"] = account(cash=10 * SOL - 445 * SOL // 100,
                                   positions=held)
        # mark the held coin at cost so equity stays 10 SOL
        batches[5]["marks"] = [mark(other, 1700, 30_000_000_000)]
        orders = drive(bot, batches)
        buys = [o for per in orders for o in per if o["side"] == "buy"]
        for buy in buys:
            self.assertLessEqual(int(buy["quote_lamports"]), 50_000_000)


class TestTimeStopAndPyramidGate(unittest.TestCase):
    def test_time_stop_recycles_dead_ticket(self):
        m = mint("T1")
        bot = botmod.TournamentBot()
        tokens = 4_000_000_000_000
        cost = 100_000_000  # mark at vq=30e9 is ~111.8M = 111.8% of cost
        batches = [
            batch_msg(0, 1000, [create(m, 1000)]),
            batch_msg(1, 2000, [], [mark(m, 2000, 29_000_000_000)],
                      acct=account(positions=[(m, tokens, cost)])),
            # held 1600 slots (> TIME_STOP 1500), mark ~104M < 110% -> sell
            batch_msg(2, 3600, [], [mark(m, 3600, 29_000_000_000)],
                      acct=account(positions=[(m, tokens, cost)])),
        ]
        orders = drive(bot, batches)
        self.assertEqual(orders[1], [])
        self.assertEqual(len(orders[2]), 1)
        self.assertEqual(orders[2][0]["side"], "sell")

    def test_no_pyramid_below_confirmed_strength(self):
        m = mint("T2")
        bot = botmod.TournamentBot()
        tokens = 4_000_000_000_000
        cost = 100_000_000
        # vq=33e9 -> mark ~135M = 135% of cost < 200% gate: no add
        batches = [
            batch_msg(0, 1000, [create(m, 1000)]),
            batch_msg(1, 1100, [trade(m, 1100, 33_000_000_000, True, user("A"), 200_000_000)],
                      acct=account(positions=[(m, tokens, cost)])),
        ]
        orders = drive(bot, batches)
        self.assertEqual([o for per in orders for o in per], [])


class TestGuardrailFiller(unittest.TestCase):
    def test_filler_round_trip_when_pace_behind(self):
        m = mint("F1")
        bot = botmod.TournamentBot()
        tokens = 1_000_000_000_000
        batches = [
            batch_msg(0, 0, []),
            batch_msg(1, 24900, [create(m, 24900)]),
            # elapsed 25000 slots, 0 coins done, pace needs 6: filler buy on
            # a liquid curve (real reserves 25 SOL). Age 100 < MIN_AGE, so
            # this cannot be a normal entry.
            batch_msg(2, 25000, [trade(m, 25000, 55_000_000_000, True, user("A"), 100_000_000)]),
            batch_msg(3, 25030, [], [mark(m, 25030, 55_000_000_000)],
                      acct=account(positions=[(m, tokens, 20_000_000)])),
        ]
        orders = drive(bot, batches)
        self.assertEqual(len(orders[2]), 1)
        self.assertEqual(orders[2][0]["side"], "buy")
        self.assertEqual(orders[2][0]["quote_lamports"], "20000000")
        self.assertEqual(len(orders[3]), 1)
        self.assertEqual(orders[3][0]["side"], "sell")


class TestSmokeDeterminism(unittest.TestCase):
    def test_two_runs_byte_identical_and_replies_valid(self):
        fixture = [json.dumps(hello_msg())]
        seq = 0
        for b in entry_scenario(mint("S1")):
            fixture.append(json.dumps(b))
            seq = b["seq"]
        # a held position that then crashes -> exercises the sell path
        tokens = 1_000_000_000_000
        fixture.append(json.dumps(batch_msg(
            6, 1701, [trade(mint("S1"), 1701, 24_000_000_000, False, user("B"), 10_000_000)],
            acct=account(positions=[(mint("S1"), tokens, 30_000_000)]))))
        fixture.append(json.dumps({"type": "done", "seq": 7,
                                   "reason": "end_of_data", "account": account()}))
        path = os.path.join(tempfile.mkdtemp(prefix="accelbot-fixture-"),
                            "fixture.ndjson")
        with open(path, "w") as fh:
            fh.write("\n".join(fixture) + "\n")
        env = dict(os.environ, PYTHONHASHSEED="0")
        outs = []
        for _ in range(2):
            with open(path, "rb") as fh:
                proc = subprocess.run(
                    [sys.executable, "-P", "-s",
                     os.path.join(REPO, "main.py")],
                    stdin=fh, capture_output=True, env=env, cwd=REPO)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode()[:2000])
            outs.append(proc.stdout)
        self.assertEqual(outs[0], outs[1], "stdout must be byte-identical")
        lines = outs[0].decode().strip().split("\n")
        self.assertEqual(len(lines), 7)  # one reply per batch
        for i, line in enumerate(lines):
            reply = json.loads(line)
            self.assertEqual(reply["type"], "reply")
            self.assertEqual(reply["seq"], i)
            self.assertLessEqual(len(reply["orders"]), 16)
            for order in reply["orders"]:
                self.assertTrue(CLIENT_ID_RE.match(order["client_id"]),
                                order["client_id"])
                self.assertIn(order["max_slippage_bps"], range(0, 10001))
                self.assertIn(order["side"], ("buy", "sell"))


if __name__ == "__main__":
    unittest.main()
