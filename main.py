"""Breadth-scaled washout rider, unseen 72h forward window.

Score: multi-horizon momentum damped in a 12h downtrend, plus
a washout term for symbols more than 4% below the 25h high
once the last hour stopped falling. Volatility normalized.
Top 5 share gross exposure scaled by market breadth, mostly
cash in broad decline, deployed in broad advance, cap 24%
under the 25% harness cap. Drift band 11% keeps fee drag
small. Brake: flatten at 10% drawdown, stand down 9 bars,
far inside the 25% guardrail. Deterministic, stdlib only.
"""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

W = ((1, 1.5), (3, 1.5), (6, 1.5), (12, 0.5), (24, 0.3))
DIP = 7.0
DIP_MIN = 0.04
DOWN_MULT = 0.15
VOL_FLOOR = 0.01
GROSS = 0.70
TOPN = 5
MINSCORE = -0.5
TEMP = 0.05
BAND = 0.11
CAP = 0.24
BRAKE = 0.10
COOLDOWN = 9
MAX_SLIP_BPS = 300
MIN_BUY = 5_000_000


class Rider:
    def __init__(self):
        self.hist = {}
        self.peak = None
        self.brake_until = -1

    def _score(self, h):
        if len(h) < 3:
            return -9.0
        def ret(n):
            return h[-1] / h[-1 - n] - 1.0 if len(h) > n else h[-1] / h[0] - 1.0
        mom = sum(w * ret(n) for n, w in W)
        if ret(12) <= 0:
            mom *= DOWN_MULT
        wash = h[-1] / max(h[-25:]) - 1.0
        dip = DIP * max(0.0, -wash - DIP_MIN) if ret(1) > 0.0 else 0.0
        rets = [math.log(h[j] / h[j - 1]) for j in range(max(1, len(h) - 12), len(h))]
        vol = math.sqrt(sum(x * x for x in rets) / len(rets)) if rets else VOL_FLOOR
        return (mom + dip) / max(vol, VOL_FLOOR)

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            self.hist.setdefault(bar["symbol"], []).append(float(bar["c"]))
        if state.warming_up:
            return []
        equity = state.equity
        if self.peak is None or equity > self.peak:
            self.peak = equity
        dd = 1.0 - equity / self.peak if self.peak else 0.0
        seq = state.seq
        if dd > BRAKE and self.brake_until < seq:
            self.brake_until = seq + COOLDOWN
            return [{"side": "sell", "symbol": s, "qty": h.qty,
                     "max_slippage_bps": 10000}
                    for s, h in sorted(state.positions.items()) if h.qty > 0]
        if seq < self.brake_until:
            return []
        symbols = [s["symbol"] for s in state.hello["symbols"] if s["symbol"] in self.hist]
        if not symbols or equity <= 0:
            return []
        scores = {s: self._score(self.hist[s]) for s in symbols}
        breadth = sum(1 for s in symbols if scores[s] > 0) / len(symbols)
        gross = GROSS * breadth
        if dd > BRAKE * 0.6:
            gross *= 0.5
        ranked = sorted(symbols, key=lambda s: -scores[s])
        chosen = [s for s in ranked[:TOPN] if scores[s] > MINSCORE]
        targets = {s: 0.0 for s in symbols}
        if chosen and gross > 0:
            wts = {s: math.exp(TEMP * scores[s]) for s in chosen}
            tot = sum(wts.values())
            for s in chosen:
                targets[s] = min(CAP, gross * wts[s] / tot)
            excess = gross - sum(targets.values())
            for s in chosen:
                if excess <= 0:
                    break
                add = min(CAP - targets[s], excess)
                targets[s] += add
                excess -= add
        orders = []
        buy_budget = state.cash
        for s in symbols:
            held = state.positions.get(s)
            cur_val = state.value(s, held.qty) if held else 0
            cur = cur_val / equity
            tgt = targets[s]
            if cur - tgt > BAND and held and held.qty > 0:
                frac = min(1.0, (cur - tgt) / cur)
                qty = int(held.qty * frac)
                if qty > 0:
                    orders.append({"side": "sell", "symbol": s, "qty": qty,
                                   "max_slippage_bps": MAX_SLIP_BPS})
            elif tgt - cur > BAND:
                amt = int(min((tgt - cur) * equity, buy_budget))
                amt = min(amt, state.weight_room(s))
                if amt >= MIN_BUY:
                    orders.append({"side": "buy", "symbol": s,
                                   "notional_quote_units": amt,
                                   "max_slippage_bps": MAX_SLIP_BPS})
                    buy_budget -= amt
        return orders[: state.hello["caps"]["max_orders_per_bar"]]


_rider = Rider()
makefun_bars.run(_rider.on_batch)
