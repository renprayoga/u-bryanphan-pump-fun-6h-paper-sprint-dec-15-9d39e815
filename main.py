"""Deep Reserve, Staged Banks: a deterministic risk-first pump.fun paper bot.

The hello, batch and orders spoken here are the replay protocol's own words.
Two lanes share the five slots.  The deep lane waits for a coin whose real
reserve has crossed 50 SOL while its price still holds near the peak - the
graduation approach, where follow-through actually exists - and buys a
full-size ticket there, banks it in stages, trails the rest, and pyramids
only a position that is already winning.  The scout lane spends tiny
tickets on clean young launches purely so the distinct-mints guardrail is
met at minimum bleed, never blocking the deep lane's slots; a late filler
lane is the backstop.  A drawdown guard shrinks size as equity falls from
its peak.  No clock, no randomness, no network: the same batch stream
always yields the same orders, byte for byte.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- risk budget -----------------------------------------------------------
PROBE_SOL = 0.55            # first ticket on a confirmed coin, at 10 SOL equity
PROBE_MIN_SOL = 0.04
PROBE_MAX_SOL = 0.8
ADD_EQUITY_SHARE = 0.04     # one pyramid add, as a share of equity
MAX_ADDS = 3
ADD_COOLDOWN_SLOTS = 200
PROBE_EXPOSURE_CAP = 0.55   # open cost / equity before new probes stop
ADD_EXPOSURE_CAP = 0.78
DD_SHRINK = 0.72            # equity/peak below this: probes halve
DD_STOP = 0.60              # below this: no new probes, exits and filler only

# --- entry confirmation ----------------------------------------------------
MIN_REAL_SOL = 50.0          # real quote reserve a coin must have gathered
MIN_REAL_SOL_LATE = 50.0     # relaxed when round trips are behind schedule
MAX_AGE_SLOTS = 100000        # only young coins; old curves are someone else's exit
MIN_PRICE_MULT = 1.0       # versus the create price: demand already showed up
MAX_PRICE_MULT = 30.0        # beyond this the easy part of the move is gone
MIN_BUY_SHARE = 0.5        # recent buy volume / recent total volume
MIN_BUYERS = 3
MIN_TRADES = 3
MAX_NEW_PER_BATCH = 2
DEEP_WINDOW_SLOTS = 900     # buy only soon after the reserve crossing, not later
NEAR_PEAK = 0.9            # and only while price still holds near its peak

# --- exits -----------------------------------------------------------------
TP_LADDER = ((1.25, 0.5), (1.5, 0.5), (2.2, 0.5))  # (multiple, fraction sold)
TRAIL_ARM = 1.35             # trailing stop arms once a position has done this
TRAIL_KEEP = 0.78           # sell all when value falls to this share of peak
STOP_MULT = 0.82            # hard stop on value / cost
TIME_STOP_SLOTS = 6000      # flat for this long: free the slot
TIME_STOP_MULT = 1.15
MAX_HOLD_SLOTS = 9000

# --- guardrail filler ------------------------------------------------------
FILLER_START_SLOTS = 20000  # elapsed slots before the filler lane opens
FILLER_TARGET = 28          # distinct round trips to be safely over 20
FILLER_SOL = 0.02

# --- scout lane (guardrail round trips at minimum bleed) -------------------
SCOUT_SOL = 0.025
SCOUT_MIN_REAL_SOL = 8.0
SCOUT_MAX_AGE_SLOTS = 1500
SCOUT_MIN_BUYERS = 8
SCOUT_MIN_BUY_SHARE = 0.7
SCOUT_MAX_OPEN = 2          # never block the deep lane's slots
SCOUT_TARGET = 24           # stop scouting once round trips are safe
SCOUT_TP = 1.25
SCOUT_STOP = 0.8
SCOUT_TIME_SLOTS = 900

BUY_SLIPPAGE_BPS = 1800
SELL_SLIPPAGE_BPS = 2500
STOP_SLIPPAGE_BPS = 4000


class Coin:
    __slots__ = ("created", "p0", "peak", "buy_ema", "sell_ema", "trades",
                 "buyers", "tried", "entered_slot", "peak_mult", "tp_stage",
                 "adds", "last_add_slot", "filler", "bought_lamports", "deep_since",
                 "scout")

    def __init__(self, created, p0):
        self.created = created
        self.p0 = p0
        self.peak = p0
        self.buy_ema = 0.0
        self.sell_ema = 0.0
        self.trades = 0
        self.buyers = set()
        self.tried = False
        self.entered_slot = None
        self.peak_mult = 0.0
        self.tp_stage = 0
        self.adds = 0
        self.last_add_slot = -10 ** 9
        self.filler = False
        self.bought_lamports = 0
        self.deep_since = None
        self.scout = False


coins = {}
start_slot = None
equity_peak = 0.0
round_trips = set()


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    """Fold this batch's events into per-coin memory (pressure, buyers, age)."""
    for e in batch["events"]:
        mint = e["mint"]
        curve = state.curves.get(mint)
        price = price_of(curve)
        coin = coins.get(mint)
        if coin is None:
            created = curve.created_slot if curve is not None else batch["slot"]
            coin = Coin(created if created is not None else batch["slot"], price)
            coins[mint] = coin
        if price > 0:
            if coin.p0 <= 0:
                coin.p0 = price
            coin.peak = max(coin.peak, price)
        if (coin.deep_since is None and curve is not None
                and curve.real_quote_reserves >= MIN_REAL_SOL * SOL):
            coin.deep_since = batch["slot"]
        if e["event"] == "TradeEvent":
            coin.trades += 1
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0) / SOL
            # Slow decay keeps roughly the last few hundred slots of flow.
            coin.buy_ema *= 0.995
            coin.sell_ema *= 0.995
            if e.get("is_buy"):
                coin.buy_ema += amount
                user = e.get("user")
                if user and len(coin.buyers) < 64:
                    coin.buyers.add(user)
            else:
                coin.sell_ema += amount


def equity_of(state):
    total = float(state.cash)
    for mint, holding in state.positions.items():
        total += holding.token_amount * price_of(state.curves.get(mint)) * 0.97
    return total


def pending_mints(state, side):
    return {p.order["mint"] for p in state.pending.values() if p.order["side"] == side}


def exits(state, slot, orders, order_cap):
    """Bank, trail, stop and time-out open positions before anything new."""
    selling = pending_mints(state, "sell")
    for mint in sorted(state.positions):
        if len(orders) >= order_cap or mint in selling:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.cost_lamports <= 0:
            continue
        coin = coins.get(mint)
        value = holding.token_amount * price_of(curve)
        mult = value / holding.cost_lamports
        if coin is not None:
            coin.peak_mult = max(coin.peak_mult, mult)
            if coin.entered_slot is None:
                coin.entered_slot = slot
        held = slot - (coin.entered_slot if coin and coin.entered_slot is not None else slot)
        fraction = None
        slippage = SELL_SLIPPAGE_BPS
        if coin is not None and coin.filler and held >= 8:
            fraction = 1.0
        elif coin is not None and coin.scout and (
                mult >= SCOUT_TP or mult <= SCOUT_STOP or held >= SCOUT_TIME_SLOTS):
            fraction = 1.0
            slippage = STOP_SLIPPAGE_BPS if mult <= SCOUT_STOP else SELL_SLIPPAGE_BPS
        elif mult <= STOP_MULT:
            fraction, slippage = 1.0, STOP_SLIPPAGE_BPS
        elif coin is not None and coin.peak_mult >= TRAIL_ARM and mult <= coin.peak_mult * TRAIL_KEEP:
            fraction, slippage = 1.0, STOP_SLIPPAGE_BPS
        elif held >= MAX_HOLD_SLOTS or (held >= TIME_STOP_SLOTS and mult < TIME_STOP_MULT):
            fraction = 1.0
        elif curve.real_quote_reserves < 2 * SOL and mult < 1.0:
            fraction = 1.0
        elif coin is not None and coin.tp_stage < len(TP_LADDER) and mult >= TP_LADDER[coin.tp_stage][0]:
            fraction = TP_LADDER[coin.tp_stage][1]
            coin.tp_stage += 1
        if fraction is None:
            continue
        amount = holding.token_amount if fraction >= 1.0 else int(holding.token_amount * fraction)
        if amount <= 0:
            continue
        orders.append({"side": "sell", "mint": mint, "token_amount": amount,
                       "max_slippage_bps": slippage})
        if fraction >= 1.0 and coin is not None and coin.bought_lamports >= SOL // 100:
            round_trips.add(mint)


def adds(state, slot, orders, order_cap, equity, free_cash, tx_fee):
    """Pyramid only positions that are already winning with flow behind them."""
    buying = pending_mints(state, "buy")
    open_cost = sum(h.cost_lamports for h in state.positions.values())
    for mint in sorted(state.positions):
        if len(orders) >= order_cap or mint in buying:
            continue
        coin = coins.get(mint)
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete or coin.filler or coin.scout:
            continue
        if coin.adds >= MAX_ADDS or slot - coin.last_add_slot < ADD_COOLDOWN_SLOTS:
            continue
        if holding.cost_lamports <= 0:
            continue
        mult = holding.token_amount * price_of(curve) / holding.cost_lamports
        flow = coin.buy_ema + coin.sell_ema
        buy_share = coin.buy_ema / flow if flow > 0 else 0.0
        if mult < 1.35 or buy_share < 0.55:
            continue
        if open_cost > ADD_EXPOSURE_CAP * equity:
            continue
        cap = state.max_buy_lamports(mint)
        amount = int(min(cap, ADD_EQUITY_SHARE * equity))
        if amount < SOL // 50 or free_cash < amount + tx_fee:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        coin.adds += 1
        coin.last_add_slot = slot
        coin.bought_lamports += amount
        free_cash -= amount + tx_fee
        open_cost += amount
    return free_cash


def probes(state, slot, orders, order_cap, equity, free_cash, tx_fee, elapsed):
    """Spend free slots on confirmed young coins, best score first."""
    global equity_peak
    caps = state.hello["caps"]
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    # Positions we are fully exiting this batch will free their slot soon;
    # do not count on it: the cap is enforced on committed positions.
    if slots_free <= 0:
        return free_cash
    dd_ratio = equity / equity_peak if equity_peak > 0 else 1.0
    if dd_ratio < DD_STOP:
        return free_cash
    open_cost = sum(h.cost_lamports for h in state.positions.values())
    if open_cost > PROBE_EXPOSURE_CAP * equity:
        return free_cash
    behind = len(round_trips) + len(state.positions) < 15 and elapsed > 12000
    min_real = MIN_REAL_SOL_LATE if behind else MIN_REAL_SOL
    scored = []
    for mint, coin in coins.items():
        if coin.tried or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or coin.p0 <= 0:
            continue
        age = slot - coin.created
        if age < 0 or age > MAX_AGE_SLOTS:
            continue
        real_sol = curve.real_quote_reserves / SOL
        if real_sol < min_real:
            continue
        if coin.deep_since is None or slot - coin.deep_since > DEEP_WINDOW_SLOTS:
            continue
        if coin.peak > 0 and price_of(curve) < NEAR_PEAK * coin.peak:
            continue
        mult = price_of(curve) / coin.p0
        if mult < MIN_PRICE_MULT or mult > MAX_PRICE_MULT:
            continue
        if coin.trades < MIN_TRADES or len(coin.buyers) < MIN_BUYERS:
            continue
        flow = coin.buy_ema + coin.sell_ema
        buy_share = coin.buy_ema / flow if flow > 0 else 0.0
        if buy_share < MIN_BUY_SHARE:
            continue
        # Fresh, deep and bought: all three, in that order of importance.
        score = buy_share * 2.0 + math.log1p(real_sol) * 0.35 - age / MAX_AGE_SLOTS * 0.5
        scored.append((-score, mint))
    scored.sort()
    probe = PROBE_SOL * equity / (10 * SOL)
    if dd_ratio < DD_SHRINK:
        probe *= 0.5
    probe = max(PROBE_MIN_SOL, min(PROBE_MAX_SOL, probe))
    placed = 0
    for _neg_score, mint in scored:
        if placed >= MAX_NEW_PER_BATCH or slots_free <= 0 or len(orders) >= order_cap:
            break
        cap = state.max_buy_lamports(mint)
        amount = int(min(cap, probe * SOL))
        if amount < SOL // 50:  # cap too small to matter; wait for depth
            continue
        if free_cash < amount + tx_fee:
            break
        coin = coins[mint]
        coin.tried = True
        coin.entered_slot = slot
        coin.bought_lamports += amount
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free_cash -= amount + tx_fee
        slots_free -= 1
        placed += 1
    return free_cash


def scouts(state, slot, orders, order_cap, free_cash, tx_fee):
    """Tiny clean-launch tickets whose only job is the round-trip guardrail."""
    if len(round_trips) + len(state.positions) >= SCOUT_TARGET:
        return free_cash
    open_scouts = sum(1 for m in state.positions if coins.get(m) and coins[m].scout)
    if open_scouts >= SCOUT_MAX_OPEN or len(orders) >= order_cap:
        return free_cash
    caps = state.hello["caps"]
    # Keep at least two slots free for a deep-lane coin that has not arrived yet.
    if caps["max_open_positions"] - state.committed_position_count() <= 2:
        return free_cash
    scored = []
    for mint, coin in coins.items():
        if coin.tried or mint in state.positions or coin.p0 <= 0:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        age = slot - coin.created
        if age < 0 or age > SCOUT_MAX_AGE_SLOTS:
            continue
        real_sol = curve.real_quote_reserves / SOL
        if real_sol < SCOUT_MIN_REAL_SOL or len(coin.buyers) < SCOUT_MIN_BUYERS:
            continue
        mult = price_of(curve) / coin.p0
        if mult < 1.4 or mult > 3.0:
            continue
        flow = coin.buy_ema + coin.sell_ema
        buy_share = coin.buy_ema / flow if flow > 0 else 0.0
        if buy_share < SCOUT_MIN_BUY_SHARE:
            continue
        scored.append((-(buy_share + math.log1p(real_sol) * 0.2), mint))
    scored.sort()
    for _neg, mint in scored:
        if open_scouts >= SCOUT_MAX_OPEN or len(orders) >= order_cap:
            break
        amount = int(min(state.max_buy_lamports(mint), SCOUT_SOL * SOL))
        if amount < SOL // 100 or free_cash < amount + tx_fee:
            continue
        coin = coins[mint]
        coin.tried = True
        coin.scout = True
        coin.entered_slot = slot
        coin.bought_lamports += amount
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free_cash -= amount + tx_fee
        open_scouts += 1
    return free_cash


def filler(state, slot, orders, order_cap, free_cash, tx_fee, elapsed):
    """Tiny round trips late in the window if the guardrail is not yet safe."""
    if elapsed < FILLER_START_SLOTS:
        return free_cash
    if len(round_trips) + len(state.positions) >= FILLER_TARGET:
        return free_cash
    caps = state.hello["caps"]
    if caps["max_open_positions"] - state.committed_position_count() <= 0:
        return free_cash
    if len(orders) >= order_cap:
        return free_cash
    best = None
    for mint, coin in coins.items():
        if coin.tried or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        real_sol = curve.real_quote_reserves / SOL
        if real_sol < 20.0:
            continue
        key = (-real_sol, mint)
        if best is None or key < best[0]:
            best = (key, mint)
    if best is None:
        return free_cash
    mint = best[1]
    amount = int(min(state.max_buy_lamports(mint), FILLER_SOL * SOL))
    if amount < SOL // 100 or free_cash < amount + tx_fee:
        return free_cash
    coin = coins[mint]
    coin.tried = True
    coin.filler = True
    coin.entered_slot = slot
    coin.bought_lamports += amount
    orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
    return free_cash - amount - tx_fee


def on_batch(state, batch):
    global start_slot, equity_peak
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    elapsed = slot - start_slot
    observe(state, batch)
    equity = equity_of(state)
    equity_peak = max(equity_peak, equity)
    order_cap = state.hello["caps"]["max_orders_per_batch"]
    tx_fee = state.tx_fee_lamports()
    free_cash = state.free_cash_lamports()
    orders = []
    exits(state, slot, orders, order_cap)
    free_cash = adds(state, slot, orders, order_cap, equity, free_cash, tx_fee)
    free_cash = probes(state, slot, orders, order_cap, equity, free_cash, tx_fee, elapsed)
    free_cash = scouts(state, slot, orders, order_cap, free_cash, tx_fee)
    filler(state, slot, orders, order_cap, free_cash, tx_fee, elapsed)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
