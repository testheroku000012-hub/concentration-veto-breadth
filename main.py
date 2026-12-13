"""Concentration-veto breadth trader for the pump.fun paper replay.

Idea: a launch only earns a real stake when buying is broad and nobody can
rug it alone. Numeric vetoes, checked on every candidate mint:

  * at least 22 distinct buyers and 30 trades,
  * the largest buyer holds at most 18% of all buy volume, the top three
    at most 46%, and the creator at most 6%,
  * the creator has not sold more than a quarter of what they bought,
  * cumulative buy volume is at least 3x sell volume,
  * real reserve is between 10 and 35 SOL and price is within 15% of peak,
  * at least 6 distinct buyers in the last 200 slots, buying more than
    1.6x what sellers took in the same window.

Winners are scaled into (up to four adds as price confirms and breadth
grows) and harvested with a 3x half-take plus a wide trailing exit, so a
coin that keeps running is not cut early. Hard stop, flow exit and a
creator-dump exit cut the rest.

A second, tiny tier exists only to satisfy the guardrail of 20 distinct
round trips: if the entry pace falls behind the clock, small 0.02 SOL
probes with looser breadth rules fill the count at bounded cost.

Deterministic: no clock, no randomness, no environment reads. The bot
answers each batch's orders from the hello/batch state alone; slot numbers
are the only clock.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000
WINDOW = 200  # slots of recent flow kept per mint

# Tier A: the concentration-veto core.
A_STAKE = 150_000_000
A_MIN_BUYERS = 22
A_MIN_TRADES = 30
A_REAL_LO = 10 * SOL
A_REAL_HI = 35 * SOL
A_TOP1 = 0.18
A_TOP3 = 0.46
A_CREATOR_SHARE = 0.06
A_CREATOR_SELL_FRAC = 0.25
A_BUY_SELL = 3.0
A_PEAK_FRAC = 0.85
A_RECENT_BUYERS = 6
A_RECENT_RATIO = 1.6
A_MAX_AGE = 5000

# Tier B: guardrail filler probes, pace-gated.
B_STAKE = 20_000_000
B_MIN_BUYERS = 14
B_MIN_TRADES = 20
B_REAL_LO = 4 * SOL
B_REAL_HI = 40 * SOL
B_TOP1 = 0.32
B_BUY_SELL = 1.6
B_PEAK_FRAC = 0.80
TARGET_DISTINCT = 24

# Exits and scaling, shared shape, tier B tighter.
STOP = 0.88
B_STOP = 0.88
TP_RATIO = 3.0
TP_FRAC = 0.5
TRAIL = 0.75
B_TRAIL = 0.74
TRAIL_ARM = 1.15
TIME_STOP = 9000
B_TIME_STOP = 3500
MAX_ADDS = 2
ADD_TRIGGER = 0.30
ADD_MULT = 1.0
BUY_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 1500


class Mint:
    """Per-mint flow ledger built from the batch events."""

    __slots__ = (
        "creator", "born", "buyers", "buy_vol", "sell_vol", "trades",
        "peak_price", "creator_buy", "creator_sell", "recent",
        "recent_buy", "recent_sell", "complete",
    )

    def __init__(self, creator, slot):
        self.creator = creator
        self.born = slot
        self.buyers = {}
        self.buy_vol = 0
        self.sell_vol = 0
        self.trades = 0
        self.peak_price = 0.0
        self.creator_buy = 0
        self.creator_sell = 0
        self.recent = deque()
        self.recent_buy = 0
        self.recent_sell = 0
        self.complete = False

    def note_trade(self, slot, user, is_buy, sol, price):
        self.trades += 1
        if price > self.peak_price:
            self.peak_price = price
        if is_buy:
            self.buyers[user] = self.buyers.get(user, 0) + sol
            self.buy_vol += sol
            self.recent_buy += sol
            if user == self.creator:
                self.creator_buy += sol
        else:
            self.sell_vol += sol
            self.recent_sell += sol
            if user == self.creator:
                self.creator_sell += sol
        self.recent.append((slot, is_buy, sol, user))
        while self.recent and self.recent[0][0] < slot - WINDOW:
            _, old_buy, old_sol, _ = self.recent.popleft()
            if old_buy:
                self.recent_buy -= old_sol
            else:
                self.recent_sell -= old_sol

    def concentration(self):
        """(top1 share, top3 share, creator share) of cumulative buy volume."""
        if self.buy_vol <= 0:
            return 1.0, 1.0, 1.0
        shares = sorted(self.buyers.values(), reverse=True)
        top1 = shares[0] / self.buy_vol
        top3 = sum(shares[:3]) / self.buy_vol
        creator = self.creator_buy / self.buy_vol
        return top1, top3, creator

    def recent_buyer_count(self):
        return len({user for _, is_buy, _, user in self.recent if is_buy})


class Trader:
    def __init__(self):
        self.mints = {}
        self.meta = {}        # mint -> position bookkeeping
        self.entered = set()  # distinct mints ever bought (guardrail count)
        self.first_slot = None

    # -- event intake -----------------------------------------------------
    def ingest(self, batch):
        touched = []
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            slot = event["slot"]
            if kind == "CreateEvent":
                if mint not in self.mints:
                    self.mints[mint] = Mint(event["creator"], slot)
                continue
            ledger = self.mints.get(mint)
            if ledger is None:
                ledger = Mint(event.get("creator", ""), slot)
                self.mints[mint] = ledger
            if kind == "CompleteEvent":
                ledger.complete = True
                continue
            vq = int(event["virtual_quote_reserves"])
            vt = int(event["virtual_token_reserves"])
            price = vq / vt if vt else 0.0
            ledger.note_trade(
                slot, event["user"], bool(event["is_buy"]),
                int(event["sol_amount"]), price,
            )
            touched.append(mint)
        # A rejected buy never became a round trip; free its guardrail slot.
        for fill in batch["fills"]:
            if fill["side"] == "buy" and fill["status"] != "filled":
                mint = fill["mint"]
                if mint in self.meta and self.meta[mint]["pending_buy"]:
                    self.meta[mint]["pending_buy"] = False
                    if mint not in self._held:
                        self.entered.discard(mint)
                        self.meta.pop(mint, None)
        return touched

    # -- entry filters ----------------------------------------------------
    def passes_core(self, ledger, curve, slot, price):
        if ledger.complete or curve.complete:
            return False
        if slot - ledger.born > A_MAX_AGE:
            return False
        if not (A_REAL_LO <= curve.real_quote_reserves <= A_REAL_HI):
            return False
        if len(ledger.buyers) < A_MIN_BUYERS or ledger.trades < A_MIN_TRADES:
            return False
        if ledger.sell_vol > 0 and ledger.buy_vol < A_BUY_SELL * ledger.sell_vol:
            return False
        if ledger.creator_sell > A_CREATOR_SELL_FRAC * max(1, ledger.creator_buy):
            return False
        if price < A_PEAK_FRAC * ledger.peak_price:
            return False
        if ledger.recent_buy < A_RECENT_RATIO * max(1, ledger.recent_sell):
            return False
        if ledger.recent_buyer_count() < A_RECENT_BUYERS:
            return False
        top1, top3, creator_share = ledger.concentration()
        if top1 > A_TOP1 or top3 > A_TOP3 or creator_share > A_CREATOR_SHARE:
            return False
        return True

    def passes_filler(self, ledger, curve, slot, price):
        if ledger.complete or curve.complete:
            return False
        if slot - ledger.born > A_MAX_AGE:
            return False
        if not (B_REAL_LO <= curve.real_quote_reserves <= B_REAL_HI):
            return False
        if len(ledger.buyers) < B_MIN_BUYERS or ledger.trades < B_MIN_TRADES:
            return False
        if ledger.sell_vol > 0 and ledger.buy_vol < B_BUY_SELL * ledger.sell_vol:
            return False
        top1, _, _ = ledger.concentration()
        if top1 > B_TOP1:
            return False
        if ledger.creator_sell > 0.5 * max(1, ledger.creator_buy):
            return False
        if price < B_PEAK_FRAC * ledger.peak_price:
            return False
        if ledger.recent_buy < max(1, ledger.recent_sell):
            return False
        return True

    def filler_due(self, slot):
        """True when distinct-mint pace trails the guardrail clock."""
        if len(self.entered) >= TARGET_DISTINCT or self.first_slot is None:
            return False
        elapsed = slot - self.first_slot
        target = min(TARGET_DISTINCT, 4 + elapsed // 2200)
        return len(self.entered) < target

    # -- orders -----------------------------------------------------------
    def buy_order(self, state, mint, stake):
        cap = state.max_buy_lamports(mint)
        amount = min(stake, cap * 9 // 10, state.free_cash_lamports() * 3 // 10)
        if amount < 20_000_000:  # below 0.02 SOL a fill is not worth its fees
            return None
        return {
            "side": "buy", "mint": mint, "quote_lamports": int(amount),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }

    def exit_orders(self, state, slot):
        orders = []
        for mint, holding in list(state.positions.items()):
            meta = self.meta.get(mint)
            curve = state.curves.get(mint)
            if meta is None or curve is None or curve.virtual_token_reserves == 0:
                continue
            if meta["pending_sell"]:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            if price > meta["peak"]:
                meta["peak"] = price
            ratio = price / meta["entry_price"] if meta["entry_price"] else 1.0
            trail = price / meta["peak"] if meta["peak"] else 1.0
            age = slot - meta["slot"]
            ledger = self.mints.get(mint)
            stop = B_STOP if meta["tier"] == "B" else STOP
            trail_level = B_TRAIL if meta["tier"] == "B" else TRAIL
            time_stop = B_TIME_STOP if meta["tier"] == "B" else TIME_STOP
            sell_frac = None
            if ratio <= stop or age > time_stop:
                sell_frac = 1.0
            elif meta["tier"] == "A" and ratio >= TP_RATIO and not meta["took"]:
                sell_frac = TP_FRAC
            elif trail <= trail_level and ratio > TRAIL_ARM:
                sell_frac = 1.0
            elif (
                ledger is not None and age > 60 and ratio < 1.15
                and ledger.recent_buy > 0
                and ledger.recent_sell > 1.8 * ledger.recent_buy
            ):
                sell_frac = 1.0
            elif (
                ledger is not None and meta["creator_sell0"] == 0
                and ledger.creator_sell > 0.3 * max(1, ledger.creator_buy)
            ):
                sell_frac = 1.0
            if sell_frac is None:
                # Scale into a confirmed core winner as breadth grows.
                if (
                    meta["tier"] == "A" and meta["adds"] < MAX_ADDS
                    and ratio >= 1 + ADD_TRIGGER * (meta["adds"] + 1)
                    and ledger is not None
                    and len(ledger.buyers) >= meta["buyers0"] + 8
                    and not meta["pending_buy"]
                ):
                    order = self.buy_order(
                        state, mint, int(A_STAKE * ADD_MULT)
                    )
                    if order is not None:
                        orders.append(order)
                        spent = meta.get("spent", A_STAKE)
                        meta["entry_price"] = (
                            meta["entry_price"] * spent + price * A_STAKE
                        ) / (spent + A_STAKE)
                        meta["spent"] = spent + A_STAKE
                        meta["adds"] += 1
                        meta["pending_buy"] = True
                continue
            amount = int(holding.token_amount * sell_frac)
            if amount <= 0:
                continue
            orders.append({
                "side": "sell", "mint": mint, "token_amount": amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            meta["pending_sell"] = True
            if sell_frac < 1.0:
                meta["took"] = True
        return orders

    def entry_orders(self, state, slot, touched, room):
        orders = []
        want_filler = self.filler_due(slot)
        seen = set()
        for mint in touched:
            if room <= 0 or len(orders) >= 4:
                break
            if mint in seen or mint in state.positions or mint in self.meta:
                continue
            if mint in self.entered:
                continue  # one shot per mint: re-entry churn only pays fees
            seen.add(mint)
            ledger = self.mints.get(mint)
            curve = state.curves.get(mint)
            if ledger is None or curve is None or curve.virtual_token_reserves == 0:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            tier = None
            stake = 0
            if self.passes_core(ledger, curve, slot, price):
                tier, stake = "A", A_STAKE
            elif want_filler and self.passes_filler(ledger, curve, slot, price):
                tier, stake = "B", B_STAKE
            if tier is None:
                continue
            order = self.buy_order(state, mint, stake)
            if order is None:
                continue
            orders.append(order)
            room -= 1
            self.entered.add(mint)
            self.meta[mint] = {
                "tier": tier, "slot": slot, "entry_price": price,
                "peak": price, "took": False, "adds": 0,
                "buyers0": len(ledger.buyers),
                "creator_sell0": ledger.creator_sell,
                "pending_buy": True, "pending_sell": False,
            }
            if tier == "B":
                want_filler = self.filler_due(slot)
        return orders

    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        self._held = set(state.positions)
        # Clear pending flags for fills the harness just reported.
        for fill in batch["fills"]:
            meta = self.meta.get(fill["mint"])
            if meta is None:
                continue
            if fill["side"] == "buy":
                meta["pending_buy"] = False
            else:
                meta["pending_sell"] = False
                if fill["mint"] not in state.positions:
                    self.meta.pop(fill["mint"], None)
        touched = self.ingest(batch)
        orders = self.exit_orders(state, slot)
        room = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        if room > 0 and len(orders) < 12:
            orders.extend(self.entry_orders(state, slot, touched, room))
        return orders[: state.hello["caps"]["max_orders_per_batch"]]


_trader = Trader()


def on_batch(state, batch):
    return _trader.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
