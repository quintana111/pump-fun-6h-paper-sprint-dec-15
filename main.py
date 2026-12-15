"""Pump.fun 6H Paper Sprint (Dec 15) -- selective momentum bot.

Fresh design (not the equal-weight baseline): watch every mint from its
first sighting, enter only young mints whose price has risen clearly from
its first print AND whose recent flow is dominated by buys, size about
0.8 SOL per position (capped at 1% of real reserves), and exit on
take-profit, stop-loss, a trailing stop, or staleness. Completed curves
are closed by the harness itself (``_complete_`` closes), so no manual
sell is sent for them -- one would be rejected as ``token_complete``.
One shot per mint; a rejected buy is never re-entered.

Determinism: integer math only, no floats, no randomness, no wall clock,
no environment reads. Exits iterate sorted position keys and entries
follow batch event order, so two runs produce byte-identical action logs.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

# --- strategy parameters (all in lamports / bps unless noted) ---
TARGET_BUY_LAMPORTS = 800_000_000      # ~0.8 SOL per position
MIN_BUY_LAMPORTS = 100_000_000         # ~0.1 SOL: below this fees dominate
MAX_BUYS_PER_BATCH = 3                 # selective: at most 3 new entries per batch
MIN_TRADES = 6                         # need a minimum of observed trades
RECENT_WINDOW = 25                     # last N trades used for the flow check
MIN_RECENT_TRADES = 5
RISE_MIN_BPS = 1500                    # +15% from the first price seen
RISE_MAX_BPS = 8000                    # +80%: already ran too far, skip the top
FLOW_MIN_BUY_LAMPORTS = 100_000_000    # >= 0.1 SOL of buys in the recent window
MAX_AGE_SLOTS = 20000                  # enter only young mints
ENTRY_CUTOFF_SLOTS = 45000             # stop opening late in the 6h window
TAKE_PROFIT_BPS = 2000                 # +20%
STOP_LOSS_BPS = -1000                  # -10%
TRAIL_ARM_BPS = 1200                   # trailing stop arms once up +12%
TRAIL_GIVEBACK_BPS = 800               # sell if it gives back 8 points from the peak
STALE_SLOTS = 6000                     # time-based exit for stale positions
MAX_SLIPPAGE_BPS = 800                 # 8% slippage cap on every order
CASH_BUFFER_LAMPORTS = 100_000_000     # keep ~0.1 SOL spare when sizing buys


class MintTrack:
    """Per-mint state built from the replayed event stream only."""

    __slots__ = (
        "first_vq", "first_vt", "created_slot", "first_seen_slot",
        "trades", "buy_sol", "sell_sol", "recent", "complete",
    )

    def __init__(self, first_vq, first_vt, created_slot, seen_slot):
        self.first_vq = first_vq
        self.first_vt = first_vt
        self.created_slot = created_slot
        self.first_seen_slot = seen_slot
        self.trades = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.recent = deque(maxlen=RECENT_WINDOW)
        self.complete = False


# Module-level tracking, keyed by mint. Dicts keep insertion order and are
# only ever looked up by key; no set is ever iterated, keeping runs identical.
tracks = {}
bought = set()
dead = set()
peaks = {}
entry_slots = {}
first_slot = None


def _rise_bps(track, cur_vq, cur_vt):
    """Rise from the first price seen, in bps (price = vq / vt)."""
    if track.first_vq <= 0 or track.first_vt <= 0 or cur_vq <= 0 or cur_vt <= 0:
        return None
    num = cur_vq * track.first_vt - track.first_vq * cur_vt
    den = track.first_vq * cur_vt
    return num * 10000 // den


def _pnl_bps(tokens, cost_lamports, cur_vq, cur_vt):
    """Mark-to-market PnL against the cost basis, in bps."""
    if tokens <= 0 or cost_lamports <= 0 or cur_vq <= 0 or cur_vt <= 0:
        return None
    value = tokens * cur_vq // cur_vt
    return (value - cost_lamports) * 10000 // cost_lamports


def _note_trade(track, is_buy, sol_lamports):
    track.trades += 1
    track.recent.append((is_buy, sol_lamports))
    if is_buy:
        track.buy_sol += sol_lamports
    else:
        track.sell_sol += sol_lamports


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = state.slot

    # --- fold this batch's events into per-mint tracking ---
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            if mint not in tracks:
                tracks[mint] = MintTrack(
                    int(e["virtual_quote_reserves"]),
                    int(e["virtual_token_reserves"]),
                    e["slot"], e["slot"],
                )
        elif kind == "TradeEvent":
            track = tracks.get(mint)
            if track is None:
                track = MintTrack(
                    int(e["virtual_quote_reserves"]),
                    int(e["virtual_token_reserves"]),
                    None, e["slot"],
                )
                tracks[mint] = track
            _note_trade(track, bool(e["is_buy"]), int(e["sol_amount"]))
        else:  # CompleteEvent
            track = tracks.get(mint)
            if track is not None:
                track.complete = True
            dead.add(mint)
    for m in batch["marks"]:
        mint = m["mint"]
        if mint not in tracks:
            tracks[mint] = MintTrack(
                int(m["virtual_quote_reserves"]),
                int(m["virtual_token_reserves"]),
                None, m["slot"],
            )

    pending_buy = set()
    pending_sell = set()
    for p in state.pending.values():
        if p.order["side"] == "buy":
            pending_buy.add(p.order["mint"])
        else:
            pending_sell.add(p.order["mint"])

    # --- position bookkeeping: entry slot + peak PnL per held mint ---
    for mint in list(entry_slots):
        if mint not in state.positions and mint not in pending_sell:
            entry_slots.pop(mint, None)
            peaks.pop(mint, None)
    for mint in state.positions:
        if mint not in entry_slots:
            entry_slots[mint] = state.slot

    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    tx_fee = state.tx_fee_lamports()
    orders = []

    # --- exits first: TP / SL / trailing stop / stale ---
    for mint in sorted(state.positions):
        if len(orders) >= max_orders:
            break
        if mint in pending_sell:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            # Complete curves are closed by the harness itself; a manual
            # sell here would be rejected as token_complete.
            continue
        if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
            continue
        pnl = _pnl_bps(
            holding.token_amount, holding.cost_lamports,
            curve.virtual_quote_reserves, curve.virtual_token_reserves,
        )
        if pnl is None:
            continue
        if mint in peaks:
            if pnl > peaks[mint]:
                peaks[mint] = pnl
        else:
            peaks[mint] = pnl
        age = state.slot - entry_slots.get(mint, state.slot)
        sell = False
        if pnl >= TAKE_PROFIT_BPS:
            sell = True
        elif pnl <= STOP_LOSS_BPS:
            sell = True
        elif peaks[mint] >= TRAIL_ARM_BPS and pnl <= peaks[mint] - TRAIL_GIVEBACK_BPS:
            sell = True
        elif age >= STALE_SLOTS:
            sell = True
        if sell:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })

    # --- entries: young, rising, buy-dominated mints only ---
    if state.slot - first_slot <= ENTRY_CUTOFF_SLOTS:
        slots_free = caps["max_open_positions"] - state.committed_position_count()
        free = state.free_cash_lamports()
        buys = 0
        checked = set()
        for e in batch["events"]:
            if buys >= MAX_BUYS_PER_BATCH or len(orders) >= max_orders or slots_free <= 0:
                break
            if e["event"] != "TradeEvent":
                continue
            mint = e["mint"]
            if mint in checked or mint in bought or mint in dead:
                continue
            checked.add(mint)
            if mint in state.positions or mint in pending_buy:
                continue
            curve = state.curves.get(mint)
            if curve is None:
                continue
            if curve.complete:
                dead.add(mint)
                continue
            track = tracks.get(mint)
            if track is None or track.trades < MIN_TRADES:
                continue
            base_slot = track.created_slot if track.created_slot is not None else track.first_seen_slot
            if state.slot - base_slot > MAX_AGE_SLOTS:
                dead.add(mint)
                continue
            if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
                continue
            rise = _rise_bps(track, curve.virtual_quote_reserves, curve.virtual_token_reserves)
            if rise is None or rise < RISE_MIN_BPS:
                continue
            if rise > RISE_MAX_BPS:
                dead.add(mint)
                continue
            buy_recent = 0
            sell_recent = 0
            for is_buy, sol in track.recent:
                if is_buy:
                    buy_recent += sol
                else:
                    sell_recent += sol
            if len(track.recent) < MIN_RECENT_TRADES:
                continue
            if buy_recent < FLOW_MIN_BUY_LAMPORTS or buy_recent < 2 * sell_recent:
                continue
            if track.buy_sol <= track.sell_sol:
                continue
            amount = state.max_buy_lamports(mint)
            if amount > TARGET_BUY_LAMPORTS:
                amount = TARGET_BUY_LAMPORTS
            if amount < MIN_BUY_LAMPORTS:
                continue
            if free < amount + tx_fee + CASH_BUFFER_LAMPORTS:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            bought.add(mint)
            free -= amount + tx_fee
            slots_free -= 1
            buys += 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
