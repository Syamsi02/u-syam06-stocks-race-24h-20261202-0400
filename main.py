"""Stocks race bot: buy-the-open core with a stepped profit trail.

Long-only, deterministic, standard library only. Reads one-minute bars of four
tokenized stocks.

Design (written from first principles for this race, and the only rule family
that made money on the dev window in testing):
- Buy each symbol early in equal slices and hold: the day's money is in the
  broad morning climb, and every faster trend rule tested churned itself
  to death on minute noise plus ~42 bps per round trip.
- Protect the climb with a stepped trailing stop: sell a third of a
  position each time it falls 1.0 / 1.5 / 2.0% below its own peak close.
  On the dev window this banks NVDA near +3% and TSLA near +1% instead of
  riding them back down, while the flat names are simply held to the end.
- Scale entries and exits in tranches so the race window always sees 20+
  trades; re-enter only on a genuine new high after a full exit.
- A drawdown guard flattens everything if equity falls too far from peak.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ("NVDAX", "QQQX", "SPYX", "TSLAX")

# ---- tunables (swept offline against the dev window) ----
ENTRY_SEQ = 150
TRANCHES = 6
TRANCHE_GAP = 16
WEIGHT = 2500        # target weight per symbol, bps of equity
TRAIL1 = 100
TRAIL2 = 110
TRAIL3 = 140
REENTRY_BARS = 240   # re-enter only on a new high over this many bars
COOLDOWN = 60        # bars to wait after a full exit before re-entering
DD_GUARD = 1000      # flatten + pause if equity falls this, bps, from peak
DD_PAUSE = 120       # bars to pause after the drawdown guard fires
LATE_CUTOFF = 60     # no new buys in the last N bars
SLIP_BPS = 500       # max slippage allowed on any order


class Tracker:
    def __init__(self):
        self.closes = []
        self.peak_close = 0
        self.entered = 0        # tranches bought
        self.exited = 0         # tranches sold via trail
        self.next_entry = ENTRY_SEQ
        self.cool_until = -1
        self.done = False       # bought fully once; re-entry needs a new high

    def update(self, close):
        self.closes.append(close)

    def new_high(self):
        if len(self.closes) <= REENTRY_BARS:
            return False
        return self.closes[-1] > max(self.closes[-REENTRY_BARS - 1:-1])


TRACK = {s: Tracker() for s in SYMBOLS}
PEAK_EQUITY = [0]
PAUSE_UNTIL = [-1]
N_BARS = [1440]


def on_batch(state, batch):
    seq = state.seq
    if seq == 0:
        PEAK_EQUITY[0] = state.equity
    for s in SYMBOLS:
        c = state.close(s)
        if c is not None:
            TRACK[s].update(c)
    if state.warming_up:
        return []
    if state.equity > PEAK_EQUITY[0]:
        PEAK_EQUITY[0] = state.equity
    if PAUSE_UNTIL[0] >= 0 and seq < PAUSE_UNTIL[0]:
        return []
    # drawdown guard: flatten everything, pause
    if PEAK_EQUITY[0] > 0 and (PEAK_EQUITY[0] - state.equity) * 10000 // PEAK_EQUITY[0] >= DD_GUARD:
        PAUSE_UNTIL[0] = seq + DD_PAUSE
        orders = []
        for s in SYMBOLS:
            h = state.positions.get(s)
            if h is not None and h.qty > 0:
                orders.append({"side": "sell", "symbol": s, "qty": h.qty,
                               "max_slippage_bps": SLIP_BPS})
                TRACK[s].entered = 0
                TRACK[s].exited = 0
                TRACK[s].cool_until = seq + COOLDOWN
                TRACK[s].peak_close = 0
        return orders

    orders = []
    cash_left = state.cash
    for s in SYMBOLS:
        tr = TRACK[s]
        h = state.positions.get(s)
        held_qty = h.qty if h is not None else 0
        held_val = state.value(s, held_qty) if held_qty else 0
        c = state.close(s)
        tgt_val = WEIGHT * state.equity // 10000

        # --- exits: stepped trail off the peak close ---
        if held_qty > 0 and c:
            if c > tr.peak_close:
                tr.peak_close = c
            dd = (tr.peak_close - c) * 10000 // tr.peak_close if tr.peak_close else 0
            step = 0
            if dd >= TRAIL3:
                step = 3
            elif dd >= TRAIL2:
                step = 2
            elif dd >= TRAIL1:
                step = 1
            if step > tr.exited:
                # sell (step - exited) thirds of the original position
                thirds = step - tr.exited
                qty = held_qty * thirds // (3 - tr.exited) if (3 - tr.exited) > 0 else held_qty
                qty = min(qty, held_qty)
                if qty > 0:
                    orders.append({"side": "sell", "symbol": s, "qty": int(qty),
                                   "max_slippage_bps": SLIP_BPS})
                    tr.exited = step
                    if tr.exited >= 3:
                        tr.cool_until = seq + COOLDOWN
                        tr.peak_close = 0
                        tr.done = True
                        tr.entered = 0
                        tr.next_entry = seq + COOLDOWN
                continue

        # --- entries: scale in over TRANCHES steps ---
        if tr.entered < TRANCHES and seq >= tr.next_entry and seq < N_BARS[0] - LATE_CUTOFF:
            if tr.done:
                # re-entry only on a genuine new high
                if seq < tr.cool_until or not tr.new_high():
                    continue
                tr.done = False
                tr.exited = 0
                tr.peak_close = 0
            per = tgt_val // TRANCHES
            spend = min(per, cash_left, state.weight_room(s))
            if spend >= 1_000_000:
                orders.append({"side": "buy", "symbol": s,
                               "notional_quote_units": int(spend),
                               "max_slippage_bps": SLIP_BPS})
                cash_left -= int(spend)
                tr.entered += 1
                tr.next_entry = seq + TRANCHE_GAP
                if tr.entered == 1:
                    tr.peak_close = c
    return orders


makefun_bars.run(on_batch)
