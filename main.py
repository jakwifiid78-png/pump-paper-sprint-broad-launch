#!/usr/bin/env python3
"""Pump.fun Paper Sprint bot — "many small hands, no whale, out in a minute."

Paper money only: this bot speaks agent-fun/replay/v2 against the house
replay and never touches a wallet, a key, or the network.

What the development window taught us (24h of frozen pump.fun chain data in
the kit, 1,222 coins, simulated with the real caps, 2-slot latency, 125 bps
trade fees and the tx fee on every order):

* Chasing momentum the obvious way loses. A 2-minute net-inflow signal on
  any coin finished about -2.8 SOL over the dev day; big-coin momentum,
  graduation sniping, dip-buying established coins and threshold-cross
  launches (buy when the reserve first prints 10 or 20 SOL) all lost too,
  because the round trip costs ~2.5% in fees and the fill arrives 2 slots
  after the crowd.
* The launches that keep going for the next minute are the *broad* ones:
  many distinct buyers, buy volume at least 2.5x sell volume, and no single
  buyer supplying more than a quarter of the buy volume. One whale printing
  the whole move is the exit liquidity signal, not the entry signal.
  Restricting to young coins (age <= 700 slots) whose real reserve is still
  1-10 SOL keeps every stake small (the size cap is 1% of reserve) and the
  move young.
* Exits matter more than entries: +15% take-profit, -8% stop, a 5% trail
  once up 8%, and a hard 300-slot time exit. Letting winners "run" gave the
  gains back; a tighter stop than -8% was shaken out by normal noise.

That rule set simulated +0.13 SOL over the 24h dev window (114 trades, 45
wins) and stayed near flat-to-positive in each 6-hour slice
(-0.03 / +0.09 / -0.11 / +0.16 SOL, 25-30 trades per slice), versus the
multi-SOL losses of every aggressive variant. It is a small-edge,
small-variance bot by design: the guardrails ask for round trips of at
least 0.01 SOL on at least 20 coins with drawdown under 50%, and only a
net PnL above zero is paid, so survival with a slight positive drift beats
one heroic coin.

Pacing: the final is six hours (roughly 90,000 slots at the dev window's
slot rate). If distinct coins bought fall behind the pace needed for the
20-coin bar, the filters loosen one step, then a second step late in the
window — qualifying with slightly worse trades beats not qualifying.
Each coin is bought at most once, so every trade adds a distinct coin.

Determinism: no clock, no environment, no randomness; candidates are sorted
by score then mint, so both graded executions send identical orders.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000
WINDOW = 100            # slots of flow the entry signal reads (~25 seconds)
TAKE_PROFIT = 0.15
STOP_LOSS = 0.08
TRAIL_ARM = 1.08        # trail only after the position has been up 8%
TRAIL_GIVEBACK = 0.05
MAX_HOLD_SLOTS = 300  # about a minute: after that the launch move is over
FEE_FRACTION = 0.0125   # 95 bps protocol + 30 bps creator, for valuing exits
MIN_BUY = 11_000_000    # above the 0.01 SOL round-trip bar, with margin
CAP_USE = 0.90          # leave headroom: the reserve can shrink in 2 slots
FINAL_SLOTS = 90_000    # ~6 hours at the dev window's slot rate

# (max age, min reserve, max reserve, min unique buyers, buy/sell ratio,
#  biggest-buyer share cap, min net inflow SOL, min net as fraction of reserve)
STRICT = (700, 1.0, 10.0, 8, 2.5, 0.25, 1.0, 0.20)
LOOSE = (1500, 1.0, 12.0, 6, 1.6, 0.40, 0.7, 0.10)
QUALIFY = (6000, 1.2, 25.0, 4, 1.1, 0.60, 0.3, 0.03)

history = {}      # mint -> deque of (slot, signed lamports, user, is_buy)
first_seen = {}   # mint -> slot, fallback when a curve has no create slot
bought = set()    # every mint ever bought: one trade per coin
meta = {}         # mint -> [entry slot, peak value]
start_slot = None


def sell_value(curve, tokens):
    """Lamports a full sell would roughly return, after trade fees."""
    vq, vt = curve.virtual_quote_reserves, curve.virtual_token_reserves
    if vq <= 0 or vt <= 0 or tokens <= 0:
        return 0.0
    gross = vq - vq * vt / (vt + tokens)
    return gross * (1.0 - FEE_FRACTION)


def rule_set(slot):
    """Strict normally; loosen only when the 20-coin pace is at risk."""
    elapsed = slot - start_slot
    pace = 26 * min(elapsed, FINAL_SLOTS) / FINAL_SLOTS
    if elapsed > 72_000 and len(bought) < 22:
        return QUALIFY
    if len(bought) < pace - 5 or (elapsed > 54_000 and len(bought) < 20):
        return LOOSE
    return STRICT


def on_batch(state, batch):
    global start_slot
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        first_seen.setdefault(mint, slot)
        if e["event"] != "TradeEvent":
            continue
        h = history.setdefault(mint, deque())
        amount = int(e["quote_amount"])
        h.append((e["slot"], amount if e["is_buy"] else -amount, e["user"], e["is_buy"]))
        while h and h[0][0] < slot - 400:
            h.popleft()
        touched.append(mint)

    orders = []
    pending_mints = {p.order["mint"] for p in state.pending.values()}

    # --- exits first: the clock and the stop outrank any new idea ---
    for mint, holding in list(state.positions.items()):
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in pending_mints:
            continue
        m = meta.setdefault(mint, [slot, float(holding.cost_lamports)])
        value = sell_value(curve, holding.token_amount)
        m[1] = max(m[1], value)
        cost = holding.cost_lamports or 1
        ret = value / cost - 1.0
        if (
            ret >= TAKE_PROFIT
            or ret <= -STOP_LOSS
            or (m[1] > cost * TRAIL_ARM and value < m[1] * (1.0 - TRAIL_GIVEBACK))
            or slot - m[0] > MAX_HOLD_SLOTS
        ):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": 10_000})
            pending_mints.add(mint)
            meta.pop(mint, None)

    # --- entries: broad, young, whale-free launches only ---
    caps = state.hello["caps"]
    room = caps["max_open_positions"] - state.committed_position_count()
    if room <= 0:
        return orders[: caps["max_orders_per_batch"]]
    age_max, r_min, r_max, ub_min, ratio, big_cap, net_min, net_frac = rule_set(slot)
    candidates = []
    for mint in dict.fromkeys(touched):
        if mint in bought or mint in state.positions or mint in pending_mints:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        reserve = curve.real_quote_reserves / SOL
        if not r_min <= reserve <= r_max:
            continue
        created = curve.created_slot if curve.created_slot is not None else first_seen[mint]
        if slot - created > age_max:
            continue
        recent = [t for t in history.get(mint, ()) if t[0] >= slot - WINDOW]
        buys = [t for t in recent if t[3]]
        if not buys:
            continue
        net = sum(t[1] for t in recent) / SOL
        buy_vol = sum(t[1] for t in buys) / SOL
        sell_vol = buy_vol - net
        unique_buyers = len({t[2] for t in buys})
        biggest = max(t[1] for t in buys) / SOL
        if net < net_min or net < net_frac * reserve:
            continue
        if unique_buyers < ub_min:
            continue
        if buy_vol < ratio * max(sell_vol, 0.01):
            continue
        if biggest > big_cap * buy_vol:
            continue
        score = net / max(reserve, 1.0) + unique_buyers / 50.0
        candidates.append((-score, mint))
    candidates.sort()

    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    for _neg_score, mint in candidates:
        if room <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        amount = int(state.max_buy_lamports(mint) * CAP_USE)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 10_000})
        bought.add(mint)
        free -= amount + tx
        room -= 1
    return orders[: caps["max_orders_per_batch"]]


if __name__ == "__main__":
    makefun_bot.run(on_batch)
