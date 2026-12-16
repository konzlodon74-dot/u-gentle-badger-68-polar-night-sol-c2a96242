"""Polar Night SOL: deterministic momentum rotation on hourly bars.

Ranks the universe by a blend of 6h and 24h trailing return minus a
volatility penalty, holds the top names with genuinely positive momentum,
rebalances every few bars, drops to cash when momentum turns, and runs a
small fallback rotation so the minimum trade count is met even in a flat
market. No clock, no environment, no randomness: identical input bars give
identical orders byte for byte.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

HISTORY = {}
TRADES_ISSUED = [0]
RESERVED_CASH = [0]
SLIPPAGE_BPS = 150
REBALANCE_EVERY = 3
MAX_HOLDINGS = 3
TARGET_WEIGHT = 0.30
TOTAL_SCORED_BARS = 72
STOP_OPENING_AT = 65


def record_closes(state):
    for symbol in sorted(state.symbols):
        close = state.close(symbol)
        if close is not None and close > 0:
            HISTORY.setdefault(symbol, []).append(close)


def trailing_return(closes, hours):
    if len(closes) <= hours:
        if len(closes) < 3:
            return None
        hours = len(closes) - 1
    past = closes[-1 - hours]
    if past <= 0:
        return None
    return closes[-1] / past - 1.0


def hourly_volatility(closes, window=24):
    recent = closes[-(window + 1):]
    if len(recent) < 4:
        return 0.0
    rets = [math.log(recent[i] / recent[i - 1]) for i in range(1, len(recent)) if recent[i - 1] > 0]
    if len(rets) < 3:
        return 0.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


def score_symbol(symbol):
    closes = HISTORY.get(symbol, [])
    ret6 = trailing_return(closes, 6)
    ret24 = trailing_return(closes, 24)
    if ret6 is None or ret24 is None:
        return None
    vol = hourly_volatility(closes)
    score = 0.6 * ret6 + 0.4 * ret24 - 0.5 * vol
    return score, ret6, ret24


def ranked_symbols(state):
    scored = []
    for symbol in sorted(state.symbols):
        result = score_symbol(symbol)
        if result is not None:
            scored.append((symbol, result[0], result[1], result[2]))
    scored.sort(key=lambda row: (-row[1], row[0]))
    return scored


def desired_holdings(state, scored_bar):
    if scored_bar >= STOP_OPENING_AT:
        return []
    ranked = ranked_symbols(state)
    picks = []
    for symbol, score, ret6, ret24 in ranked:
        if len(picks) >= MAX_HOLDINGS:
            break
        if score > 0.001 and ret6 > 0.002 and ret24 > -0.01:
            picks.append(symbol)
    return picks


def min_notional(state):
    caps = state.hello.get("caps", {}) if isinstance(state.hello, dict) else {}
    for key in ("min_notional_quote_units", "min_notional"):
        if key in caps:
            try:
                return max(1, int(caps[key]))
            except (TypeError, ValueError):
                pass
    scale = int(state.hello["capital"]["quote_scale"])
    return 25 * 10 ** scale


def capped_buy_amount(state, symbol, amount):
    spendable = state.cash - RESERVED_CASH[0]
    amount = min(amount, spendable, state.weight_room(symbol))
    floor = min_notional(state)
    while amount > floor:
        impact = state.impact_bps(symbol, amount)
        if impact is None or impact <= 60:
            break
        amount //= 2
    return amount


def buy_order(state, symbol, amount):
    amount = capped_buy_amount(state, symbol, int(amount))
    if amount < min_notional(state):
        return None
    RESERVED_CASH[0] += amount
    TRADES_ISSUED[0] += 1
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": amount,
        "max_slippage_bps": SLIPPAGE_BPS,
    }


def sell_order(state, symbol, fraction=1.0):
    holding = state.positions.get(symbol)
    if holding is None or holding.qty <= 0:
        return None
    qty = int(holding.qty * fraction)
    if qty <= 0:
        qty = holding.qty
    TRADES_ISSUED[0] += 1
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": qty,
        "max_slippage_bps": SLIPPAGE_BPS,
    }


def fallback_rotation(state, scored_bar):
    """Guarantee the minimum trade count in a dead-flat market."""
    if TRADES_ISSUED[0] >= 10 or scored_bar < 34 or scored_bar >= STOP_OPENING_AT:
        return []
    if scored_bar % 4 != 2:
        return []
    ranked = ranked_symbols(state)
    symbol = ranked[0][0] if ranked else "SOL"
    if symbol in state.positions:
        order = sell_order(state, symbol, 0.5)
    else:
        order = buy_order(state, symbol, state.equity * 12 // 100)
    return [order] if order else []


def on_batch(state, batch):
    RESERVED_CASH[0] = 0
    record_closes(state)
    if state.warming_up:
        return []
    scored_bar = state.seq - state.warmup_bars
    if scored_bar < 0 or scored_bar >= TOTAL_SCORED_BARS:
        return []
    orders = []
    picks = desired_holdings(state, scored_bar)
    pick_set = set(picks)
    rebalance = scored_bar % REBALANCE_EVERY == 0

    for symbol in sorted(state.positions):
        if symbol in pick_set and scored_bar < STOP_OPENING_AT:
            continue
        result = score_symbol(symbol)
        momentum_dead = result is not None and result[1] < -0.02
        if rebalance or momentum_dead:
            if scored_bar >= STOP_OPENING_AT and not momentum_dead:
                continue
            order = sell_order(state, symbol)
            if order:
                orders.append(order)

    cash_heavy = state.equity > 0 and state.cash > state.equity * 15 // 100
    if picks and (rebalance or cash_heavy) and scored_bar < STOP_OPENING_AT:
        target_value = state.equity * int(TARGET_WEIGHT * 100) // 100
        for symbol in picks:
            holding = state.positions.get(symbol)
            held_value = state.value(symbol, holding.qty) if holding else 0
            shortfall = target_value - held_value
            if shortfall > 0:
                order = buy_order(state, symbol, shortfall)
                if order:
                    orders.append(order)

    if not orders:
        orders = fallback_rotation(state, scored_bar)
    return orders[:8]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
