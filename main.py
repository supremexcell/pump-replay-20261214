"""Launch-window scalper for the pump.fun 6h paper replay.

Protocol shape (agent-fun/replay/v2): the harness opens with a hello
message describing caps and fees, then streams one batch per slot.
Every batch carries that slot's chain events, price marks for held
coins, and any fills that landed; the reply is a list of orders.

Strategy in one paragraph: most pump.fun launches spike or die
within a handful of slots, and orders fill two slots late, so this
bot only buys the launch itself -- inside the first few slots after
the CreateEvent, while the tape still looks like one creator buying
their own coin rather than a coordinated bundle. Positions are cut
within slots on a take-profit, a stop, a creator sell, or a short
time stop. A pacing ladder keeps the 20-coin guardrail fed: when
completed round trips fall behind schedule the entry filter relaxes
in steps, down to an emergency step that takes almost any liquid
coin at minimum size. Everything is deterministic -- no wall clock,
no randomness, and any iteration that can affect the orders is
either sorted or follows event order.
"""

import os
import sys

_VENDOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
if _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)
import makefun_bot

LAMPORTS = 1_000_000_000
TX_FEE = 105_000          # base + priority fee charged per transaction
FEE_KEEP = 9875           # 1 - (95 + 30) bps curve fees, per 10_000
COUNTED_FLOOR = 10_000_000  # a round trip counts at >= 0.01 SOL bought

PARAMS = {
    # strict launch window (ladder step 0)
    "entry_age": 4,               # latest slot offset from creation to buy
    "creator_min": 500_000_000,   # creator's create-slot buy, lamports
    "creator_max": 2_000_000_000,
    "crowd_max": 2,               # other buyers tolerated before entry
    "runup_min": 1.0,             # spot / create price must sit in window
    "runup_max": 1.45,
    "reserves_min": 1_250_000_000,  # real quote reserves floor
    # order sizing
    "ticket": 100_000_000,        # wanted ticket before the 1% harness cap
    "ticket_floor": 10_300_000,   # never send a buy below this
    "small_creator_edge": 1_000_000_000,
    "small_creator_frac": 0.8,    # shrink tickets under the edge
    # exits
    "take_profit": 0.25,
    "stop_loss": -0.15,
    "max_hold": 4,                # slots from fill to forced exit
    "buy_slippage_bps": 550,
    "sell_slippage_bps": 10000,   # exits must land; slippage uncapped
    # pacing ladder: one finished round trip per `pace_slots`.
    # 4000 (not the precedent's 3400): on dev data the slower pace
    # trades fewer, better launches -- it improved the 14:20-20:20Z
    # final-hours window, the worst 6h window, and the full 24h
    # grade, while the ladder still lands 24-25 counted coins even
    # at a quarter of the dev launch rate.
    "pace_slots": 4000,
    "step1_at": 1,                # pace deficit that unlocks each step
    "step2_at": 3,
    "step3_at": 6,
    # ladder step 1: wider launch window, small fixed ticket
    "s1_creator_max": 4_000_000_000,
    "s1_crowd_max": 8,
    "s1_runup_max": 3.0,
    "s1_age": 20,
    "s1_ticket": 12_000_000,
    # ladder step 2: wider still
    "s2_creator_max": 6_000_000_000,
    "s2_crowd_max": 20,
    "s2_runup_max": 6.0,
    "s2_age": 120,
    "s2_ticket": 11_000_000,
    # ladder step 3 (emergency): guardrail compliance beats trade quality
    "s3_crowd_max": 1000,
    "s3_runup_min": 0.05,
    "s3_runup_max": 50.0,
    "s3_age": 5000,
    "s3_ticket": 11_000_000,
    "s3_reserves_min": 500_000_000,
    "s3_unknown_min": 1_030_000_000,  # coins first seen mid-flight
    # risk brake
    "brake_drawdown": 0.10,       # stop opening past this equity drawdown
}


def spot_price(curve):
    """Quote per token from virtual reserves; 0 when unusable."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def liquidation_value(token_amount, curve):
    """Net lamports a full sell would return right now, fees included."""
    if curve is None or token_amount <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    gross = token_amount * curve.virtual_quote_reserves // (
        curve.virtual_token_reserves + token_amount)
    if gross > curve.real_quote_reserves:
        gross = curve.real_quote_reserves
    return gross * FEE_KEEP // 10000 - TX_FEE


class Coin:
    """What the tape has shown about one launch so far."""

    __slots__ = ("created_slot", "create_price", "creator", "creator_bought",
                 "crowd", "creator_sold", "buy_volume", "sell_volume")

    def __init__(self, slot, price, creator):
        self.created_slot = slot
        self.create_price = price
        self.creator = creator
        self.creator_bought = 0
        self.crowd = set()
        self.creator_sold = False
        self.buy_volume = 0
        self.sell_volume = 0


class Scalper:
    """Deterministic launch scalper driven one batch at a time."""

    def __init__(self, overrides=None):
        params = dict(PARAMS)
        if overrides:
            params.update(overrides)
        self.p = params
        self.coins = {}          # mint -> Coin, every launch observed
        self.open_since = {}     # mint -> slot its buy filled
        self.attempted = set()   # mints with a filled or pending buy
        self.buy_pending = set()
        self.sell_pending = set()
        self.finished = 0        # completed round trips observed
        self.start_slot = None
        self.equity_peak = None
        self.braked = False

    # ------------------------------------------------------------------
    # bookkeeping
    # ------------------------------------------------------------------
    def _ingest(self, batch):
        if self.start_slot is None:
            self.start_slot = batch["slot"]
        still_held = {pos["mint"] for pos in batch["account"]["positions"]}
        for fill in batch["fills"]:
            mint = fill["mint"]
            if fill["side"] == "buy":
                self.buy_pending.discard(mint)
                if fill["status"] == "filled":
                    self.open_since.setdefault(mint, fill["slot"])
                else:
                    # a refused buy never opened a position; the coin
                    # may be attempted again while it stays eligible
                    self.attempted.discard(mint)
            else:
                self.sell_pending.discard(mint)
                if (fill["status"] == "filled" and mint in self.open_since
                        and mint not in still_held):
                    del self.open_since[mint]
                    self.finished += 1
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                vt = int(event["virtual_token_reserves"])
                vq = int(event["virtual_quote_reserves"])
                self.coins[mint] = Coin(event["slot"], vq / vt if vt else 0.0,
                                        event.get("creator", ""))
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                if coin is None:
                    continue
                amount = int(event["quote_amount"])
                if event["is_buy"]:
                    coin.buy_volume += amount
                    if event["user"] == coin.creator:
                        if event["slot"] == coin.created_slot:
                            coin.creator_bought += amount
                    else:
                        coin.crowd.add(event["user"])
                else:
                    coin.sell_volume += amount
                    if event["user"] == coin.creator:
                        coin.creator_sold = True
            elif kind == "CompleteEvent":
                if mint in self.open_since:
                    del self.open_since[mint]
                    self.finished += 1

    def _equity(self, state):
        total = state.cash
        for mint in sorted(state.positions):
            value = liquidation_value(state.positions[mint].token_amount,
                                      state.curves.get(mint))
            if value > 0:
                total += value
        return total

    def _ladder_step(self, state):
        """0 = strict; higher steps mean the guardrail pace is behind."""
        origin = self.start_slot if self.start_slot is not None else state.slot
        due = (state.slot - origin) // self.p["pace_slots"]
        done = self.finished + len(state.positions) + len(self.buy_pending)
        deficit = due - done
        if deficit >= self.p["step3_at"]:
            return 3
        if deficit >= self.p["step2_at"]:
            return 2
        if deficit >= self.p["step1_at"]:
            return 1
        return 0

    # ------------------------------------------------------------------
    # entry filter
    # ------------------------------------------------------------------
    def _window(self, step):
        """(creator_lo, creator_hi, crowd_cap, runup_lo, runup_hi, age)."""
        p = self.p
        if step == 0:
            return (p["creator_min"], p["creator_max"], p["crowd_max"],
                    p["runup_min"], p["runup_max"], p["entry_age"])
        if step == 1:
            return (0, p["s1_creator_max"], p["s1_crowd_max"],
                    p["runup_min"], p["s1_runup_max"], p["s1_age"])
        if step == 2:
            return (0, p["s2_creator_max"], p["s2_crowd_max"],
                    p["runup_min"], p["s2_runup_max"], p["s2_age"])
        return (0, 1_000_000_000_000, p["s3_crowd_max"],
                p["s3_runup_min"], p["s3_runup_max"], p["s3_age"])

    def _acceptable(self, coin, curve, step):
        lo, hi, crowd_cap, runup_lo, runup_hi, _age = self._window(step)
        if coin.creator_sold and step != 3:
            return False
        if not lo <= coin.creator_bought <= hi:
            return False
        if len(coin.crowd) > crowd_cap:
            return False
        floor = self.p["s3_reserves_min"] if step == 3 else self.p["reserves_min"]
        if curve.real_quote_reserves < floor:
            return False
        price = spot_price(curve)
        if price <= 0 or coin.create_price <= 0:
            return False
        return runup_lo <= price / coin.create_price <= runup_hi

    def _ticket(self, coin, step, cap):
        p = self.p
        if step == 1:
            return min(p["s1_ticket"], cap)
        if step == 2:
            return min(p["s2_ticket"], cap)
        if step == 3:
            return min(p["s3_ticket"], cap)
        amount = min(p["ticket"], cap)
        if coin is not None and coin.creator_bought < p["small_creator_edge"]:
            shrunk = int(amount * p["small_creator_frac"])
            amount = max(p["ticket_floor"], shrunk) if amount >= p["ticket_floor"] else amount
        return amount

    # ------------------------------------------------------------------
    # one batch in, orders out
    # ------------------------------------------------------------------
    def on_batch(self, state, batch):
        p = self.p
        self._ingest(batch)
        slot = state.slot
        orders = []
        order_budget = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()

        equity = self._equity(state)
        if self.equity_peak is None or equity > self.equity_peak:
            self.equity_peak = equity
        if self.equity_peak and equity < self.equity_peak * (1 - p["brake_drawdown"]):
            self.braked = True

        # exits before entries, in sorted mint order
        for mint in sorted(state.positions):
            if len(orders) >= order_budget:
                break
            if mint in self.sell_pending:
                continue
            curve = state.curves.get(mint)
            if curve is not None and curve.complete:
                continue
            holding = state.positions[mint]
            opened = self.open_since.setdefault(mint, slot)
            value = liquidation_value(holding.token_amount, curve)
            gain = ((value - holding.cost_lamports) / holding.cost_lamports
                    if holding.cost_lamports > 0 else 0.0)
            coin = self.coins.get(mint)
            creator_left = coin is not None and coin.creator_sold
            if (creator_left or gain >= p["take_profit"]
                    or gain <= p["stop_loss"] or slot - opened >= p["max_hold"]):
                if holding.token_amount > 0:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": holding.token_amount,
                                   "max_slippage_bps": p["sell_slippage_bps"]})
                    self.sell_pending.add(mint)

        if self.braked:
            return orders

        step = self._ladder_step(state)
        _lo, _hi, _crowd, _rlo, _rhi, max_age = self._window(step)
        spendable = state.free_cash_lamports()
        slots_free = (state.hello["caps"]["max_open_positions"]
                      - state.committed_position_count())
        considered = set()
        for event in batch["events"]:
            if len(orders) >= order_budget or slots_free <= 0:
                break
            if event["event"] != "TradeEvent":
                continue
            mint = event["mint"]
            if mint in considered:
                continue
            considered.add(mint)
            if mint in self.attempted or mint in state.positions:
                continue
            if mint in self.buy_pending or mint in self.sell_pending:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            coin = self.coins.get(mint)
            if coin is None:
                # only the emergency step buys coins first seen mid-flight
                if step != 3 or curve.real_quote_reserves < p["s3_unknown_min"]:
                    continue
            else:
                if slot - coin.created_slot > max_age:
                    continue
                if not self._acceptable(coin, curve, step):
                    continue
            amount = self._ticket(coin, step, state.max_buy_lamports(mint))
            if amount < p["ticket_floor"] or spendable < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint, "quote_lamports": amount,
                "max_slippage_bps": 10000 if step == 3 else p["buy_slippage_bps"],
            })
            self.buy_pending.add(mint)
            self.attempted.add(mint)
            spendable -= amount + tx
            slots_free -= 1
        return orders


def main():
    scalper = Scalper()
    makefun_bot.run(scalper.on_batch)


if __name__ == "__main__":
    main()
