#!/usr/bin/env python3
"""Paper sprint bot for the Dec 15 six-hour pump.fun replay.

Bonding-curve coins mostly bleed out; the rare one bursts and
then collapses just as fast. So this bot does not predict, it
confirms: a curve must already hold real money, already be
climbing, and still be climbing in the last few batches before
a small ticket goes in. Six small tickets at most, half the
stack always in cash, and four exits race each other: bank the
gain, cut the loss, trail the peak, or age out. Breadth over
conviction, every time, deterministically.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# Sizing: six tickets, never more than half the stack at risk.
TICKET_LAMPORTS = LAMPORTS * 3 // 4
SMALLEST_TICKET = 10_000_000
CASH_FLOOR = LAMPORTS * 5  # of the 10 SOL paper stack
MAX_POSITIONS = 6

# Entry gate: real money in the curve, a climb already proven.
MIN_CURVE_SOL = 2.0
MAX_CURVE_SOL = 70
MIN_TRADES_SEEN = 8
MEMORY_BATCHES = 24
RISE_FLOOR = 0.03
RISE_CEILING = 0.30
STILL_CLIMBING = 0.005

# Exits, as fractions of entry cost. Bank early: bursts fade.
BANK_AT = 0.10
CUT_AT = -0.055
TRAIL_ARMS_AT = 0.06
TRAIL_GIVES_BACK = 0.035
MAX_HOLD_BATCHES = 45
COOLDOWN_BATCHES = 150  # a sold mint rests before any re-entry


class Book:
    """Everything the bot remembers between batches."""

    def __init__(self):
        self.batch = 0
        self.prices = {}
        self.entry_batch = {}
        self.peak_gain = {}
        self.ever_bought = set()
        self.cooldown_until = {}


book = Book()


def curve_price(curve):
    """Spot price in lamports per token, or None for a dead curve."""
    if curve.virtual_token_reserves <= 0:
        return None
    if curve.virtual_quote_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def remember_prices(state):
    for mint in sorted(state.curves):
        curve = state.curves[mint]
        if curve.complete:
            continue
        price = curve_price(curve)
        if price is None:
            continue
        trail = book.prices.setdefault(mint, deque(maxlen=MEMORY_BATCHES))
        if trail and trail[-1][0] == book.batch:
            continue
        trail.append((book.batch, price))


def momentum(mint):
    """(rise over memory, rise over last few batches), or None."""
    trail = book.prices.get(mint)
    if not trail or len(trail) < 6:
        return None
    oldest = trail[0][1]
    recent = trail[-4][1]
    latest = trail[-1][1]
    if oldest <= 0 or recent <= 0:
        return None
    return latest / oldest - 1.0, latest / recent - 1.0


def position_gain(state, mint):
    held = state.positions[mint]
    curve = state.curves.get(mint)
    if held.token_amount <= 0 or held.cost_lamports <= 0 or curve is None:
        return None
    price = curve_price(curve)
    if price is None:
        return None
    return held.token_amount * price / held.cost_lamports - 1.0


def exit_orders(state):
    orders = []
    for mint in sorted(state.positions):
        gain = position_gain(state, mint)
        if gain is None:
            continue
        book.entry_batch.setdefault(mint, book.batch)
        peak = max(book.peak_gain.get(mint, gain), gain)
        book.peak_gain[mint] = peak
        aged_out = book.batch - book.entry_batch[mint] >= MAX_HOLD_BATCHES
        gave_back = peak >= TRAIL_ARMS_AT and gain <= peak - TRAIL_GIVES_BACK
        if gain >= BANK_AT or gain <= CUT_AT or gave_back or aged_out:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": state.positions[mint].token_amount,
                "max_slippage_bps": 800,
            })
            book.cooldown_until[mint] = book.batch + COOLDOWN_BATCHES
            book.entry_batch.pop(mint, None)
            book.peak_gain.pop(mint, None)
    return orders


def candidate_score(state, mint):
    """Higher is better; None means do not touch this coin."""
    curve = state.curves[mint]
    if curve.complete or mint in state.positions:
        return None
    if book.batch < book.cooldown_until.get(mint, 0):
        return None
    curve_sol = curve.real_quote_reserves / LAMPORTS
    if curve_sol < MIN_CURVE_SOL or curve_sol > MAX_CURVE_SOL:
        return None
    if curve.trades < MIN_TRADES_SEEN:
        return None
    seen = momentum(mint)
    if seen is None:
        return None
    rise, recent = seen
    if rise < RISE_FLOOR or rise > RISE_CEILING:
        return None
    if recent < STILL_CLIMBING:
        return None
    if state.max_buy_lamports(mint) < SMALLEST_TICKET:
        return None
    novelty = 0.0 if mint in book.ever_bought else 10.0
    sweet_spot = 1.0 - abs(rise - 0.10)
    depth = min(curve_sol / 25.0, 1.0)
    return novelty + sweet_spot + depth * 0.25 + recent


def entry_orders(state, free_slots):
    if free_slots <= 0:
        return []
    scored = []
    for mint in sorted(state.curves):
        value = candidate_score(state, mint)
        if value is not None:
            scored.append((value, mint))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    orders = []
    spendable = state.free_cash_lamports() - CASH_FLOOR
    for _value, mint in scored:
        if len(orders) >= free_slots or spendable < SMALLEST_TICKET:
            break
        # Breadth first: cover many mints before revisiting any.
        if mint in book.ever_bought and len(book.ever_bought) < 30:
            continue
        cap = state.max_buy_lamports(mint) * 95 // 100
        size = min(TICKET_LAMPORTS, cap, spendable)
        if size < SMALLEST_TICKET:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": size,
            "max_slippage_bps": 600,
        })
        book.ever_bought.add(mint)
        book.entry_batch[mint] = book.batch
        book.peak_gain[mint] = 0.0
        spendable -= size + state.tx_fee_lamports()
    return orders


def on_batch(state, batch):
    book.batch += 1
    remember_prices(state)
    orders = exit_orders(state)
    leaving = {order["mint"] for order in orders}
    held = len([m for m in state.positions if m not in leaving])
    orders.extend(entry_orders(state, MAX_POSITIONS - held))
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
