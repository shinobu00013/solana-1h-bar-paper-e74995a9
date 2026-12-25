"""Residual-dip reclaim bot for hourly Solana bars (paper trading only).

Idea: on a 1h horizon, chasing the strongest names pays the spread twice and
usually buys the local top. The edge worth harvesting is the opposite: a name
that has fallen materially *more than the basket* over the last 12 hours
(idiosyncratic dislocation, not market beta), is down in absolute terms too,
and whose latest bar already closes in the upper half of its range -- the
first sign sellers are done. A second, deeper sleeve buys 24h capitulation
(-4% or worse) on the same reclaim condition. Both sleeves refuse to catch a
basket that is still in freefall over the last 3 hours.

Risk is mechanical: at most three positions of 22% of equity each, a +2.5%
profit target, a -3% stop, and a 14-bar time stop, whichever comes first.
Everything else sits in cash, so a falling market is mostly watched, not
ridden. Deterministic: no clock, no randomness, no network.
"""

import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

RESID_LOOKBACK = 12        # hours for the residual (vs basket median) signal
RESID_DROP = 0.02          # must lag the basket median by at least 2%
DEEP_LOOKBACK = 24         # hours for the capitulation sleeve
DEEP_DROP = 0.04           # absolute 24h fall of at least 4%
RECLAIM_MIN = 0.5          # close in the upper half of the bar's range
FREEFALL_3H = -0.015       # basket median 3h return floor for any entry
WEIGHT = 0.22              # equity fraction per position
MAX_POSITIONS = 3
TARGET = 0.025
STOP = -0.03
TIME_STOP_BARS = 14
BUY_SLIPPAGE_BPS = 250
SELL_SLIPPAGE_BPS = 500

closes = {}   # symbol -> list of closes (ints, price scale cancels in ratios)
ranges = {}   # symbol -> list of (low, high)
entered = {}  # symbol -> (seq of buy decision, close at decision)


def _return(symbol, bars):
    hist = closes.get(symbol, [])
    if len(hist) <= bars:
        return None
    return hist[-1] / hist[-1 - bars] - 1.0


def _reclaimed(symbol):
    low, high = ranges[symbol][-1]
    if high <= low:
        return False
    return (closes[symbol][-1] - low) / (high - low) >= RECLAIM_MIN


def _candidates(symbols):
    """Entry symbols for this bar, best dislocation first, capped by sleeve."""
    picks = []
    resid = {s: _return(s, RESID_LOOKBACK) for s in symbols}
    resid = {s: r for s, r in resid.items() if r is not None}
    if len(resid) >= 4:
        basket = statistics.median(resid.values())
        ranked = sorted(resid, key=lambda s: resid[s] - basket)
        for symbol in ranked:
            if len(picks) >= 2:
                break
            if resid[symbol] - basket > -RESID_DROP:
                continue
            if resid[symbol] > 0.0:
                continue
            if _reclaimed(symbol):
                picks.append(symbol)
    deep = {s: _return(s, DEEP_LOOKBACK) for s in symbols}
    deep = {s: r for s, r in deep.items() if r is not None}
    if deep and len(picks) < MAX_POSITIONS:
        for symbol in sorted(deep, key=lambda s: deep[s]):
            if deep[symbol] > -DEEP_DROP:
                continue
            if symbol not in picks and _reclaimed(symbol):
                picks.append(symbol)
            break
    return picks


def on_batch(state, batch):
    for bar in batch["bars"]:
        symbol = bar["symbol"]
        closes.setdefault(symbol, []).append(int(bar["c"]))
        ranges.setdefault(symbol, []).append((int(bar["l"]), int(bar["h"])))

    if state.warming_up:
        return []

    symbols = [s["symbol"] for s in state.hello["symbols"] if s["symbol"] in closes]
    orders = []

    # Exits first; a sell's proceeds cannot fund a same-bar buy, so when any
    # exit fires this bar we only sell and re-evaluate entries next bar.
    for symbol, holding in list(state.positions.items()):
        mark = entered.get(symbol)
        if mark is None or symbol not in closes:
            continue
        seq_in, close_in = mark
        move = closes[symbol][-1] / close_in - 1.0
        if move >= TARGET or move <= STOP or state.seq - seq_in >= TIME_STOP_BARS:
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": holding.qty,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            entered.pop(symbol, None)
    if orders:
        return orders

    # Forget marks for positions the harness no longer shows (rejected buy,
    # end-of-window flatten) so a stale mark never blocks a fresh entry.
    for symbol in list(entered):
        if symbol not in state.positions and state.seq - entered[symbol][0] > 1:
            entered.pop(symbol, None)

    room = MAX_POSITIONS - len(state.positions)
    if room <= 0:
        return []

    # Basket freefall guard: no dip-buying while the median name is still
    # dropping hard over the last three hours.
    recent = [_return(s, 3) for s in symbols]
    recent = [r for r in recent if r is not None]
    if recent and statistics.median(recent) < FREEFALL_3H:
        return []

    cash = state.cash
    for symbol in _candidates(symbols):
        if room <= 0:
            break
        if symbol in state.positions or symbol in entered:
            continue
        size = int(state.equity * WEIGHT)
        size = min(size, state.weight_room(symbol), int(cash * 0.98))
        if size < int(state.hello["fees"]["min_notional_quote_units"]):
            continue
        orders.append({
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": size,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        entered[symbol] = (state.seq, closes[symbol][-1])
        cash -= size
        room -= 1
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
