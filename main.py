#!/usr/bin/env python3
"""BTC 4h scalp race bot — "Patient Mosaic" (fix build, 2 Dec 2026).

Built for make.fun btc-race-4h-20261201-1000 (agent-fun/bars-replay/v1).
Long only, one position, paper money. All decisions causal (closes and
depths seen so far), deterministic arithmetic: no clock, no environment,
no randomness, no files. Same bars give the same orders every run.

This is the diagnosed fix of "Poised Mosaic" after the 24h final
(2 Dec: rank 664/5,976, +$6.96, 33 trades, +$0.21/trade, DD 1.19%).
The 24h top-50 median was 4 trades at $5.50/trade with the same
drawdown (1.16%) — winner-level risk for a fifth of the return.
Three measured problems, and the fix for each:

  1. PnL/trade 10-25x too low; fees ate 37% of gross. $150 scalps
     banking ~30 bps against a 26 bps round trip leave nothing.
     Fix: trend slice $400 -> $650 (strong setups $600 -> $900), and
     the scalp trail now arms at +45 bps peak (was 30) so a banked
     scalp clears ~2x round-trip cost.
  2. Underexposure in the move that pays. One hour was 174% of the
     24h total; halving size after a single losing trend slice shrank
     exactly that ride. Fix: size halves only after TWO consecutive
     losing trend slices. A $300 cash reserve while trades < 20 keeps
     the guardrail valve funded (a $900 slice otherwise starves it —
     caught in playoff: 4/40 windows missed the trade guardrail).
  3. Chop bleed from small scalps in dead hours. Fix: the scalp-arm
     raise above, plus the existing budget (20-24 trades then stop)
     and pacing valve stay as they were.

What the playoff REJECTED (tested, not assumed): a from-scratch
"sliced ride" rebuild (dev gate FAIL -3.41, guardrail 1/16 — in
240-bar windows, entry-at-the-high + wide trail buys tops); wider
trail 160-250 bps (dev +8.43 -> +3.32); trend_z 1.6 (dev FAIL);
$200 scalps; stop 55/75/90 (no aggregate effect across 40 seeds).

Playoff (replica harness, 21 windows + 40 seed-sweep windows):
  Poised Mosaic: dev +5.70, trend-set mean +1.56, mean240 -1.05,
                 worst DD 0.86%, guardrail 61/61
  This bot:      dev +8.43, trend-set mean +3.22, mean240 -1.03,
                 worst DD 1.26%, guardrail 61/61
Equal overall mean, double the trend capture, +48% dev margin; the
cost is ~$3 more bleed in down windows, where neither bot reaches
the paid cutoff anyway.

Kept from Poised Mosaic (ablation-proven): 45-bar z >= 1.8 sustained
4 of 8 bars + at the 45-bar high + EMA8 > EMA21 trend entry, 130 bps
trail, -65 bps stop, momentum scalps with vol floor, regime gate
(no buys at z <= -1.2), 14 bps impact cap, sizes halve at 90 bps
drawdown, recovery valve, pacing valve to 20 trades.
"""

import json
import math
import sys

# --- money -----------------------------------------------------------------
QUOTE = 1_000_000  # quote units per USDC
MIN_NOTIONAL = 100 * QUOTE
TREND_NOTIONAL = 650 * QUOTE
TREND_HALVED = 325 * QUOTE
SCALP_NOTIONAL = 150 * QUOTE
VALVE_NOTIONAL = 120 * QUOTE
TREND_STRONG = 900 * QUOTE
MAX_SLIPPAGE_BPS = 100
ROUNDTRIP_COST_BPS = 26
MAX_IMPACT_BPS = 14

# --- trend slice -----------------------------------------------------------
TREND_BACK = 45
TREND_Z_EXCEPTIONAL = 2.2
TRAIL_BPS = 130
TREND_HOLD_BARS = 160

# --- scalp slice -----------------------------------------------------------
SCALP_BACK = 10
DIP_FLOOR_BPS = 30
BOUNCE_MAX_BPS = 45
DIP_AGE_MAX = 6
SCALP_TP_BPS = 55
SCALP_SL_BPS = 40
SCALP_HOLD_BARS = 30
MAX_SCALPS = 2

# --- regime ----------------------------------------------------------------
Z_DOWN_BLOCK = -1.2

# --- trade budget / pacing ---------------------------------------------------
BUDGET_NORMAL = 20
BUDGET_HARD = 24
BUDGET_RECOVERY = 30
PACE_END_BAR = 200
RECOVERY_FLOOR = 975 * QUOTE


class Slice:
    __slots__ = ("kind", "qty", "entry_close", "entry_bar", "peak", "dip_low", "fast")

    def __init__(self, kind, qty, entry_close, entry_bar, dip_low=0.0, fast=False):
        self.kind = kind
        self.qty = qty
        self.entry_close = entry_close
        self.entry_bar = entry_bar
        self.peak = entry_close
        self.dip_low = dip_low
        self.fast = fast


class Strategy:
    """Pure decision logic, driven identically by the wire loop and the
    lab backtester."""

    def __init__(self, params=None):
        p = {"recovery": True,
             "trend_z": 1.8, "trend_stop": 65, "scalp_trail": True,
             "scalp_mode": "mom",
             "trend_pers": 4, "mom_thr": 20.0, "trend_size": None,
             "scalp_hold": 60, "scalp_gap": 6, "trend_back": 45,
             "trail": TRAIL_BPS, "hold": TREND_HOLD_BARS,
             "strong": TREND_STRONG, "halve_after": 2,
             "scalp_arm": 45, "scalp_trail_bps": 25, "scalp_size": SCALP_NOTIONAL, "dd_guard": 90.0,
             "budget_hard": BUDGET_HARD}
        if params:
            p.update(params)
        self.p = p
        self.closes = []
        self.depths = []
        self.logrets = []
        self.zhist = []         # last 8 z45 values, for persistence
        self.slices = []
        self.pending_buys = {}
        self.pending_sells = {}
        self.trades = 0
        self.trend_size = p.get("trend_size") or TREND_NOTIONAL
        self.trend_losses = 0
        self.ema8 = None
        self.ema21 = None
        self._seed8 = []
        self._seed21 = []
        self.equity_peak = 1000 * QUOTE
        self.seq = -1
        self.last_buy_bar = -99
        self.last_scalp_bar = -99

    # -- indicators ---------------------------------------------------------
    def _ret_bps(self, back):
        n = len(self.closes)
        if n <= back:
            return None
        return (self.closes[-1] / self.closes[-1 - back] - 1.0) * 10000.0

    def _vol_bps(self, win):
        if len(self.logrets) < win:
            return None
        rs = self.logrets[-win:]
        mean = sum(rs) / len(rs)
        var = sum((r - mean) * (r - mean) for r in rs) / len(rs)
        return math.sqrt(var)

    def _z(self):
        r = self._ret_bps(TREND_BACK)
        v = self._vol_bps(TREND_BACK) or 0.0
        if r is None or v <= 0:
            return 0.0, v
        return r / (v * math.sqrt(TREND_BACK)), v

    def _depth_change(self, back):
        n = len(self.depths)
        if n <= back or self.depths[-1 - back] <= 0:
            return None
        return self.depths[-1] / self.depths[-1 - back] - 1.0

    def _impact_bps(self, notional_units):
        if not self.depths or self.depths[-1] <= 0:
            return 0.0
        return (notional_units / QUOTE) / self.depths[-1] * 10000.0

    def _dip_setup(self, thr, bounce_min):
        """Bounce-confirmed dip: dip_low close or None. The lowest close
        of the last DIP_AGE_MAX+1 bars must be a dip low (10-bar return
        into it past -thr) aged 1..DIP_AGE_MAX bars, with the current
        close bounce_min..BOUNCE_MAX bps above it."""
        n = len(self.closes)
        if n <= SCALP_BACK + DIP_AGE_MAX:
            return None
        window = self.closes[n - 1 - DIP_AGE_MAX:]
        low = min(window)
        age = len(window) - 1 - window.index(low)
        if age < 1 or age > DIP_AGE_MAX:
            return None
        low_idx = n - 1 - age
        dip_ret = (self.closes[low_idx] / self.closes[low_idx - SCALP_BACK] - 1.0) * 10000.0
        if dip_ret > -thr:
            return None
        bounce = (self.closes[-1] / low - 1.0) * 10000.0
        if bounce < bounce_min or bounce > BOUNCE_MAX_BPS:
            return None
        return low

    # -- main decision ------------------------------------------------------
    def _eff_trades(self, n):
        pend = len(self.pending_buys) * (2 if n <= 235 else 1)
        return self.trades + len(self.slices) + pend

    def decide(self, view):
        self.seq = view["seq"]
        cash = view["cash"]
        equity = view["equity"]
        if equity > self.equity_peak:
            self.equity_peak = equity

        # 1. Reconcile fills.
        for f in view["fills"]:
            if f["side"] == "buy":
                pend = self.pending_buys.pop(f["client_id"], None)
                if pend is not None and f["status"] == "filled":
                    self.trades += 1
                    kind, ec, eb, dl, fast = pend
                    self.slices.append(Slice(kind, f["qty"], ec, eb, dl, fast))
            else:
                pend = self.pending_sells.pop(f["client_id"], None)
                if pend is not None and f["status"] == "filled":
                    self.trades += 1
                    sl, dc = pend
                    if sl.kind == "trend":
                        net = (dc / sl.entry_close - 1.0) * 10000.0 - ROUNDTRIP_COST_BPS
                        if net >= 0:
                            self.trend_losses = 0
                        else:
                            self.trend_losses += 1
                        base = self.p.get("trend_size") or TREND_NOTIONAL
                        self.trend_size = base if self.trend_losses < self.p["halve_after"] else base // 2
                elif pend is not None:
                    self.slices.append(pend[0])

        bar = view["bar"]
        if bar is None:
            return []
        close = bar["c"]
        prev = self.closes[-1] if self.closes else None
        self.closes.append(close)
        self.depths.append(bar["c_depth"])
        if prev is not None and prev > 0:
            self.logrets.append(math.log(close / prev) * 10000.0)
            if len(self.logrets) > 45:
                self.logrets.pop(0)
        self._seed8.append(close)
        if len(self._seed8) == 8:
            self.ema8 = sum(self._seed8) / 8.0
        elif len(self._seed8) > 8 and self.ema8 is not None:
            self.ema8 += (2.0 / 9.0) * (close - self.ema8)
        self._seed21.append(close)
        if len(self._seed21) == 21:
            self.ema21 = sum(self._seed21) / 21.0
        elif len(self._seed21) > 21 and self.ema21 is not None:
            self.ema21 += (2.0 / 22.0) * (close - self.ema21)
        n = len(self.closes)
        for sl in self.slices:
            if close > sl.peak:
                sl.peak = close

        orders = []
        seq = view["seq"]

        # 2. Exits.
        held_qty = sum(sl.qty for sl in self.slices)
        sell_i = 0
        for i in range(len(self.slices) - 1, -1, -1):
            sl = self.slices[i]
            held_bars = n - sl.entry_bar
            gain = (close / sl.entry_close - 1.0) * 10000.0
            if sl.kind == "trend":
                dd = (sl.peak / close - 1.0) * 10000.0
                exit_now = dd >= self.p["trail"] or gain <= -self.p["trend_stop"] \
                    or held_bars >= self.p["hold"] \
                    or (n >= 205 and self._eff_trades(n) < 20)
            elif sl.fast:
                exit_now = gain >= 35 or gain <= -25 or held_bars >= 6
            else:
                under_low = sl.dip_low > 0 and close < sl.dip_low * (1.0 - 0.0015)
                if self.p["scalp_trail"]:
                    peak_gain = (sl.peak / sl.entry_close - 1.0) * 10000.0
                    trailed = peak_gain >= self.p["scalp_arm"] and (sl.peak / close - 1.0) * 10000.0 >= self.p["scalp_trail_bps"]
                    exit_now = trailed or gain <= -SCALP_SL_BPS or under_low \
                        or held_bars >= self.p["scalp_hold"]
                else:
                    exit_now = gain >= SCALP_TP_BPS or gain <= -SCALP_SL_BPS or under_low \
                        or held_bars >= self.p["scalp_hold"]
                if not exit_now and n >= 230 and self.trades < 20:
                    exit_now = True
            if not exit_now:
                continue
            worth = sl.qty * close / 100.0
            empties = sl.qty == held_qty and not self.pending_sells
            if worth < MIN_NOTIONAL and not empties:
                continue
            cid = "s%d-%d" % (seq, sell_i)
            sell_i += 1
            self.slices.pop(i)
            held_qty -= sl.qty
            self.pending_sells[cid] = (sl, close)
            orders.append({"side": "sell", "client_id": cid, "symbol": view["symbol"],
                           "qty": str(sl.qty), "max_slippage_bps": MAX_SLIPPAGE_BPS})

        if view["warming_up"]:
            return orders

        # 3. Budget state.
        dd_bps = (self.equity_peak - equity) / self.equity_peak * 10000.0 if self.equity_peak > 0 else 0.0
        size_scale = 0.5 if dd_bps >= self.p["dd_guard"] else 1.0
        recovering = (
            self.p["recovery"] and self.trades >= BUDGET_NORMAL
            and equity < 1000 * QUOTE and equity >= RECOVERY_FLOOR
        )
        if self.trades < BUDGET_NORMAL:
            mode = "normal"
        elif self.trades < self.p["budget_hard"]:
            mode = "exceptional"
        elif self.trades < 28:
            mode = "trend_only"
        elif recovering and self.trades < BUDGET_RECOVERY:
            mode = "recovery"
        else:
            return orders

        z, vol45 = self._z()
        self.zhist.append(z)
        if len(self.zhist) > 8:
            self.zhist.pop(0)
        vol10 = self._vol_bps(SCALP_BACK) or 0.0
        r10 = self._ret_bps(SCALP_BACK)
        has_trend = any(s.kind == "trend" for s in self.slices) or \
            any(k == "trend" for k, _, _, _, _ in self.pending_buys.values())
        n_scalps = sum(1 for s in self.slices if s.kind == "scalp") + \
            sum(1 for k, _, _, _, _ in self.pending_buys.values() if k == "scalp")

        def try_buy(kind, amount, dip_low=0.0, fast=False):
            amount = int(amount)
            cap = cash
            if kind == "trend" and self.trades < 20:
                cap = cash - 300 * QUOTE
            if amount > cap:
                amount = cap
            if amount < MIN_NOTIONAL:
                return False
            if self._impact_bps(amount) > MAX_IMPACT_BPS:
                return False
            cid = "b%d" % seq
            self.last_buy_bar = n
            self.pending_buys[cid] = (kind, close, n, dip_low, fast)
            orders.append({"side": "buy", "client_id": cid, "symbol": view["symbol"],
                           "notional_quote_units": str(amount),
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            return True

        # 4. Trend entry: established trend at its high, not a blip.
        if not has_trend:
            ema_up = self.ema8 is not None and self.ema21 is not None \
                and self.ema8 > self.ema21 and close > self.ema21
            z_need = self.p["trend_z"] if mode == "normal" else TREND_Z_EXCEPTIONAL
            pers = sum(1 for zz in self.zhist if zz >= self.p["trend_z"])
            tb = self.p["trend_back"]
            hi45 = max(self.closes[-tb:]) if len(self.closes) >= tb else None
            at_high = hi45 is not None and (close / hi45 - 1.0) * 10000.0 >= -3.0
            if ema_up and at_high and pers >= self.p["trend_pers"] and z >= z_need:
                amt = self.trend_size * size_scale
                if z >= TREND_Z_EXCEPTIONAL and pers >= 5 and self.trend_size >= (self.p.get("trend_size") or TREND_NOTIONAL):
                    amt = self.p["strong"] * size_scale
                if mode == "recovery":
                    amt = TREND_HALVED
                if try_buy("trend", amt):
                    return orders

        # 5. Scalp entry: bounce-confirmed dip, pacing valve behind it.
        if (n_scalps < MAX_SCALPS or n >= 180) and n_scalps < 4 and mode in ("normal", "exceptional"):
            base_thr = max(DIP_FLOOR_BPS, 1.5 * vol10 * math.sqrt(SCALP_BACK)) if vol10 > 0 else DIP_FLOOR_BPS
            thr = base_thr
            bounce_min = 10.0
            valve = 0
            if mode == "normal" and n <= 240:
                # Pacing by trades still missing vs bars left in a
                # 240-bar window; open slices count double (their sells
                # are trades too). Past bar 240 this is not the race
                # window and the valve stays off.
                eff_trades = self._eff_trades(n)
                missing = 20 - eff_trades
                bars_left = 240 - n
                if n >= 80 and missing > bars_left / 16.0:
                    valve = 1
                    thr = max(20.0, base_thr * 0.75)
                    bounce_min = 7.0
                if n >= 140 and missing > bars_left / 11.0:
                    valve = 2
                    thr = max(12.0, base_thr * 0.55)
                    bounce_min = 5.0
                if n >= 185 and missing > bars_left / 8.0:
                    valve = 3
                    thr = 8.0
                    bounce_min = 3.0
                if n >= 218 and self.trades < 20:
                    valve = 4
                    thr = 3.0
                    bounce_min = 0.0
            low = self._dip_setup(thr, bounce_min)
            strong_dip = self._dip_setup(base_thr * 2.0, 10.0) is not None
            regime_ok = z > Z_DOWN_BLOCK or valve >= 3
            gap_ok = n - self.last_scalp_bar >= self.p["scalp_gap"]
            if self.p["scalp_mode"] == "mom" and valve == 0 and gap_ok:
                mom_thr = max(self.p["mom_thr"], 1.3 * vol10 * math.sqrt(SCALP_BACK)) if vol10 > 0 else self.p["mom_thr"]
                mom_ok = r10 is not None and r10 >= mom_thr and z >= 0.3 \
                    and self.ema21 is not None and close > self.ema21
                if mom_ok and (mode == "normal" or r10 >= 2.0 * mom_thr):
                    self.last_scalp_bar = n
                    try_buy("scalp", self.p["scalp_size"] * size_scale, close * 0.996)
                    return orders
                low = None
            if low is not None and regime_ok and (mode == "normal" or strong_dip):
                amt = VALVE_NOTIONAL if valve else self.p["scalp_size"] * size_scale
                try_buy("scalp", amt, low, fast=valve >= 3)
                return orders
            # Plain-dip valve (levels 3-4): no bounce requirement left.
            if mode == "normal" and valve >= 3 and r10 is not None and r10 <= -thr:
                try_buy("scalp", VALVE_NOTIONAL, close, fast=True)
                return orders
            # Forced guardrail buys: window nearly over, trades short.
            eff_trades = self._eff_trades(n)
            spacing = 3 if n >= 220 else 4
            if mode == "normal" and n >= 180 and n <= 236 and eff_trades < 20 \
                    and n - self.last_buy_bar >= spacing:
                try_buy("scalp", VALVE_NOTIONAL, close, fast=True)

        return orders


# ---------------------------------------------------------------- wire loop

def _fprice(v):
    return int(v) / 100000.0  # price_scale 5


def run():
    strat = Strategy()
    symbol = None
    warmup = 0
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            symbol = msg["symbols"][0]["symbol"]
            warmup = int(msg.get("warmup_bars", 0))
            continue
        if kind == "done":
            return
        if kind != "batch":
            continue
        seq = int(msg["seq"])
        bar = None
        for b in msg.get("bars", []):
            if b.get("symbol") == symbol:
                bar = {
                    "o": _fprice(b["o"]), "h": _fprice(b["h"]),
                    "l": _fprice(b["l"]), "c": _fprice(b["c"]),
                    "o_depth": int(b["o_depth"][0]) / QUOTE,
                    "c_depth": int(b["c_depth"][0]) / QUOTE,
                }
        fills = []
        for f in msg.get("fills", []):
            if f.get("symbol") != symbol:
                continue
            fills.append({
                "client_id": f["client_id"], "side": f["side"],
                "status": f["status"], "qty": int(f.get("qty", "0")),
            })
        acct = msg["account"]
        view = {
            "seq": seq, "symbol": symbol, "bar": bar, "fills": fills,
            "cash": int(acct["cash_quote_units"]),
            "equity": int(acct["equity_quote_units"]),
            "warming_up": warmup > 0 and seq < warmup,
        }
        orders = strat.decide(view)
        out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders},
                             separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    run()
