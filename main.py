"""Pump.fun 6H Paper Sprint (Dec 15) — pyramid-ladder paper-trading bot.

Strategy (v2): enter early on a confirmed small rise with strong buy flow,
then pyramid into winners and bank in stages instead of selling everything
at one fixed target.

- Entry: a mint at most 30,000 slots old, price +6% to +60% above its first
  seen price, at least 4 trades observed, and in its last 25 trades at
  least 5 trades with at least 0.15 SOL of buys and buy SOL at least 4x
  sell SOL — a strong buy-flow gate that filters out weak breakouts. One entry per mint, 0.40 SOL target size.
- Adds: every batch while the position is up at least +10% vs average cost and the last-25-trade flow is still buy-dominated, buy 0.40 SOL (capped at 1% of real reserves) — continuous pyramid into winners.
- Partial banks: every batch while PnL is at least +30%, sell 10% of tokens held — continuous staged harvest, a remainder keeps riding the tail.
- Final exits (sell all): hard stop at PnL -8%; trailing stop once peak PnL reached +25% and PnL falls to peak minus 12 points; stale exit when
  the position is at least 8,000 slots old and PnL is below +40%.
- Completed curves are never sold by this bot (the harness closes them).

All math is integer (lamports / basis points). No floats, no randomness,
no wall clock, no environment reads. Positions are iterated in sorted
mint order and events in batch order, so two runs produce byte-identical
action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

BPS = 10_000
LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

TARGET_BUY_LAMPORTS = 400_000_000      # 0.40 SOL per buy (entry or add)
MIN_BUY_LAMPORTS = 20_000_000          # 0.02 SOL minimum buy
MIN_WINDOW_BUY_LAMPORTS = 150_000_000  # 0.15 SOL of buys in the last 25 trades
CASH_BUFFER_LAMPORTS = 100_000_000     # 0.10 SOL cash buffer kept after a buy
MAX_SLIPPAGE_BPS = 800

MAX_NEW_ENTRIES_PER_BATCH = 5
ENTRY_WINDOW_SLOTS = 90_000            # stop opening entries after first slot + this
MAX_MINT_AGE_SLOTS = 30_000            # mint age limit at entry
STALE_AGE_SLOTS = 8_000                # position age for the stale exit

ENTRY_RISE_MIN_BPS = 600               # +6%
ENTRY_RISE_MAX_BPS = 6_000             # +60%
ENTRY_MIN_TRADES = 4
ENTRY_MIN_WINDOW_TRADES = 5
WINDOW_TRADES = 25

ADD_RUNGS_BPS = (3_000, 9_000, 25_000)          # +30% / +90% / +250%
BANK_RUNGS = ((5_000, 30), (15_000, 40), (40_000, 50))  # (+50%, 30%) (+150%, 40%) (+400%, 50%)
STOP_LOSS_BPS = -800                  # -8%
TRAIL_PEAK_MIN_BPS = 2_500             # trailing stop arms at peak PnL +25%
TRAIL_DROP_BPS = 1_200                 # sell all when PnL falls 12 points below peak
STALE_PNL_MAX_BPS = 4_000              # stale exit only while PnL is below +40%

# Per-mint memory, keyed by mint, all deterministic (sorted iteration only).
_first_price = {}       # mint -> (virtual_quote_reserves, virtual_token_reserves) at first sighting
_first_seen_slot = {}   # mint -> slot first seen
_window = {}            # mint -> list of (sol_lamports, is_buy), last WINDOW_TRADES trades
_entered = set()        # mints already entered (never re-enter)
_entry_slot = {}        # mint -> slot the entry buy was decided
_adds_done = {}         # mint -> number of pyramid adds already sent
_banks_fired = {}       # mint -> set of bank-rung indexes already fired
_peak_pnl_bps = {}      # mint -> highest PnL in bps seen while holding
_first_slot = None      # slot of the first batch seen


def _pnl_bps(state, mint, holding):
    """Position PnL in bps vs average cost, or None when it cannot be priced."""
    curve = state.curves.get(mint)
    if curve is None:
        return None
    if curve.virtual_token_reserves <= 0 or holding.cost_lamports <= 0:
        return None
    if holding.token_amount <= 0:
        return None
    value = holding.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves
    return (value - holding.cost_lamports) * BPS // holding.cost_lamports


def _rise_bps(state, mint):
    """Price rise in bps vs the first price seen for this mint, or None."""
    first = _first_price.get(mint)
    curve = state.curves.get(mint)
    if first is None or curve is None:
        return None
    first_vq, first_vt = first
    if first_vq <= 0 or first_vt <= 0:
        return None
    if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
        return None
    denom = first_vq * curve.virtual_token_reserves
    return (
        (curve.virtual_quote_reserves * first_vt - first_vq * curve.virtual_token_reserves)
        * BPS
        // denom
    )


def _window_flow(mint):
    """(trade count, buy SOL lamports, sell SOL lamports) in the last 25 trades."""
    trades = _window.get(mint, [])
    buy_sol = 0
    sell_sol = 0
    for sol, is_buy in trades:
        if is_buy:
            buy_sol += sol
        else:
            sell_sol += sol
    return len(trades), buy_sol, sell_sol


def _buy_amount(state, mint, free):
    """Sized buy for this mint, or None when the cap / cash rules forbid it.

    Target 0.40 SOL, capped at 1% of real reserves, minimum 0.02 SOL, and
    free cash after the buy plus one tx fee plus a 0.10 SOL buffer must
    stay non-negative. ``free`` is the caller's running cash estimate.
    """
    cap = state.max_buy_lamports(mint)
    amount = TARGET_BUY_LAMPORTS if TARGET_BUY_LAMPORTS < cap else cap
    if amount < MIN_BUY_LAMPORTS:
        return None
    if free - amount - state.tx_fee_lamports() - CASH_BUFFER_LAMPORTS < 0:
        return None
    return amount


def on_batch(state, batch):
    global _first_slot
    slot = state.slot
    if _first_slot is None:
        _first_slot = slot

    # Remember every mint's first seen price and slot (first sighting only).
    for mint in sorted(state.curves):
        curve = state.curves[mint]
        if mint not in _first_seen_slot:
            _first_seen_slot[mint] = slot
        if mint not in _first_price:
            if curve.virtual_token_reserves > 0 and curve.virtual_quote_reserves > 0:
                _first_price[mint] = (
                    curve.virtual_quote_reserves,
                    curve.virtual_token_reserves,
                )

    # Fold this batch's trades into the per-mint last-25-trade windows.
    for event in batch["events"]:
        if event["event"] != "TradeEvent":
            continue
        mint = event["mint"]
        trades = _window.setdefault(mint, [])
        trades.append((int(event["sol_amount"]), bool(event["is_buy"])))
        if len(trades) > WINDOW_TRADES:
            del trades[: len(trades) - WINDOW_TRADES]

    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    max_positions = caps["max_open_positions"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    pending_buy = set()
    pending_sell = set()
    for pending in state.pending.values():
        if pending.order["side"] == "buy":
            pending_buy.add(pending.order["mint"])
        else:
            pending_sell.add(pending.order["mint"])

    # ---- Exits first: final exits, then partial banks. ----
    for mint in sorted(state.positions):
        if len(orders) >= max_orders:
            break
        if mint in pending_sell:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        holding = state.positions[mint]
        if holding.token_amount <= 0:
            continue
        pnl = _pnl_bps(state, mint, holding)
        if pnl is None:
            continue
        peak = _peak_pnl_bps.get(mint)
        if peak is None or pnl > peak:
            peak = pnl
            _peak_pnl_bps[mint] = peak
        age = slot - _entry_slot.get(mint, _first_seen_slot.get(mint, slot))
        final_exit = (
            pnl <= STOP_LOSS_BPS
            or (peak >= TRAIL_PEAK_MIN_BPS and pnl <= peak - TRAIL_DROP_BPS)
            or (age >= STALE_AGE_SLOTS and pnl < STALE_PNL_MAX_BPS)
        )
        if final_exit:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            free -= tx
            continue
        if pnl >= 3_000:
            amount = holding.token_amount * 10 // 100
            if amount > 0:
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": amount,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
                free -= tx

    # Drop peak records for mints no longer held.
    for mint in sorted(list(_peak_pnl_bps)):
        if mint not in state.positions:
            del _peak_pnl_bps[mint]

    # ---- New entries. ----
    committed = state.committed_position_count()
    new_entries = 0
    entries_open = slot <= _first_slot + ENTRY_WINDOW_SLOTS
    if entries_open:
        for mint in sorted(state.curves):
            if len(orders) >= max_orders:
                break
            if new_entries >= MAX_NEW_ENTRIES_PER_BATCH:
                break
            if committed >= max_positions:
                break
            if mint in _entered or mint in state.positions or mint in pending_buy:
                continue
            curve = state.curves[mint]
            if curve.complete:
                continue
            base_slot = curve.created_slot
            if base_slot is None:
                base_slot = _first_seen_slot.get(mint, slot)
            if slot - base_slot > MAX_MINT_AGE_SLOTS:
                continue
            rise = _rise_bps(state, mint)
            if rise is None or rise < ENTRY_RISE_MIN_BPS or rise > ENTRY_RISE_MAX_BPS:
                continue
            if curve.trades < ENTRY_MIN_TRADES:
                continue
            count, buy_sol, sell_sol = _window_flow(mint)
            if count < ENTRY_MIN_WINDOW_TRADES:
                continue
            if buy_sol < MIN_WINDOW_BUY_LAMPORTS or buy_sol < 4 * sell_sol:
                continue
            amount = _buy_amount(state, mint, free)
            if amount is None:
                continue
            orders.append(
                {
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            free -= amount + tx
            committed += 1
            new_entries += 1
            _entered.add(mint)
            _entry_slot[mint] = slot
            _adds_done[mint] = 0
            _banks_fired[mint] = set()

    # ---- Pyramid adds into winners. ----
    for mint in sorted(state.positions):
        if len(orders) >= max_orders:
            break
        if mint in pending_buy:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        holding = state.positions[mint]
        if holding.token_amount <= 0:
            continue
        pnl = _pnl_bps(state, mint, holding)
        if pnl is None or pnl < 1_000:
            continue
        count, buy_sol, sell_sol = _window_flow(mint)
        if count == 0 or buy_sol < sell_sol:
            continue
        amount = _buy_amount(state, mint, free)
        if amount is None:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        free -= amount + tx
        _adds_done[mint] = _adds_done.get(mint, 0) + 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
