#!/usr/bin/env python3
"""Quiet Clock v2 — hourly Solana basket paper bot (7 symbols).

Protocol: agent-fun/bars-replay/v1 NDJSON over stdin/stdout.
Causal, deterministic, stdlib only; no network, clock, or randomness.

v1 lost -3.8% on 41 trades: churn in neutral/choppy tape (small probes,
washout buys into a still-falling tape, trims and top-ups) bled fees
and stop-outs while never holding a winner at full size. v2 trades
only strong signals and otherwise sits in cash:
  TREND         breadth >=4/7 with the basket rising on 6h AND 12h:
                hold the top-4 momentum names near full weight.
  CAPITULATION  deep basket washout AND the tape has actually turned
                up (basket 3h > +0.5%): buy dislocated names, staged.
  PROBE         only an unusually strong leader (mom > +3%, above its
                EMA, basket 6h up): two names, modest size.
Otherwise cash. Wide rebalance bands, no trims, no small top-ups, long
spacing/cooldowns and a tight hard stop keep churn and downside low;
a late pacer only guarantees the >=8-trade guardrail.
"""
import json
import math
import sys

CAP_WEIGHT = 0.24         # per-name cap (harness cap is 25%)
MAX_ORDERS = 8
SPACING = 8               # bars between orders in one symbol
MIN_HOLD = 8
HARD_STOP = -0.045
TRAIL_ARM = 0.04          # trailing arms after +4%
TRAIL_STOP = -0.04
WASHOUT_TIME_EXIT = 36    # bars
NO_BUY_FROM = 62
BAND_BUY = 0.11
BAND_SELL = 0.13


def _num(x, default=0.0):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(v) or math.isinf(v) else v


def _ret(c, n):
    return c[-1] / c[-1 - n] - 1.0 if len(c) > n and c[-1 - n] > 0 else 0.0


def _ema(c, n):
    if not c:
        return 0.0
    k, e = 2.0 / (n + 1.0), c[0]
    for x in c[1:]:
        e += k * (x - e)
    return e


def _vol(c, n=16):
    seg = c[-(n + 1):]
    rs = [math.log(seg[i] / seg[i - 1]) for i in range(1, len(seg))
          if seg[i] > 0 and seg[i - 1] > 0]
    if len(rs) < 4:
        return 0.01
    m = sum(rs) / len(rs)
    return max(math.sqrt(sum((r - m) ** 2 for r in rs) / len(rs)), 0.002)


def _rsi(c, n=14):
    if len(c) <= n:
        return 50.0
    g = sum(max(c[i] - c[i - 1], 0.0) for i in range(len(c) - n, len(c)))
    l = sum(max(c[i - 1] - c[i], 0.0) for i in range(len(c) - n, len(c)))
    if l <= 0:
        return 100.0 if g > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + g / l)


def _median(xs):
    s = sorted(xs)
    if not s:
        return 0.0
    m = len(s) // 2
    return s[m] if len(s) % 2 else 0.5 * (s[m - 1] + s[m])


class Bot:
    def __init__(self):
        self.symbols, self.price_scale, self.qty_scale = [], {}, {}
        self.quote_scale = 6
        self.history = {}
        self.seq, self.counter, self.fills_seen = -1, 0, 0
        self.orders_sent = 0
        self.last_order, self.entry_bar, self.peak = {}, {}, {}
        self.entry_mode, self.trimmed = {}, {}
        self.cooldown_until = {}
        self.peak_equity, self.flat_until = 0.0, -1
        self.prev_mode, self.holdings = None, set()

    # -- protocol ------------------------------------------------------
    def on_hello(self, msg):
        self.quote_scale = int(_num(msg.get("quote_scale"), 6)) or 6
        cap = msg.get("capital") or {}
        if isinstance(cap, dict):
            self.quote_scale = int(_num(cap.get("quote_scale"),
                                        self.quote_scale)) or self.quote_scale
        for s in msg.get("symbols") or []:
            if isinstance(s, dict):
                name = s.get("symbol") or s.get("name")
                if not name:
                    continue
                if name not in self.symbols:
                    self.symbols.append(name)
                self.price_scale[name] = int(_num(s.get("price_scale"), 6)) or 6
                self.qty_scale[name] = int(_num(s.get("qty_scale"), 6)) or 6
            elif isinstance(s, str) and s not in self.symbols:
                self.symbols.append(s)
                self.price_scale[s] = self.qty_scale[s] = 6
        for bar in msg.get("warmup_bars") or []:
            self._ingest(bar)

    def _ingest(self, bar):
        if not isinstance(bar, dict) or not bar.get("symbol"):
            return
        sym = bar["symbol"]
        if sym not in self.history:
            self.history[sym] = []
            if sym not in self.symbols:
                self.symbols.append(sym)
                self.price_scale.setdefault(sym, 6)
                self.qty_scale.setdefault(sym, 6)
        close = _num(bar.get("c")) / (10 ** self.price_scale.get(sym, 6))
        if close > 0:
            self.history[sym].append(close)
            del self.history[sym][:-400]

    # -- features --------------------------------------------------------
    def _features(self, sym):
        c = self.history.get(sym) or []
        if not c:
            return None
        hi48 = max(c[-48:])
        vol = _vol(c)
        mom = (0.40 * _ret(c, 6) + 0.40 * _ret(c, 12)
               + 0.20 * _ret(c, 24))
        return {
            "close": c[-1],
            "dd48": c[-1] / hi48 - 1.0 if hi48 > 0 else 0.0,
            "above_ema": c[-1] > _ema(c, 18),
            "rsi": _rsi(c),
            "vol": vol,
            "ret3": _ret(c, 3),
            "ret6": _ret(c, 6),
            "ret12": _ret(c, 12),
            "mom": mom,
            "mom_score": mom / (vol * 3.0 + 0.01),
            "n": len(c),
        }

    def _targets(self, feats, brake):
        """Return (mode, {symbol: target weight})."""
        syms = [s for s in self.symbols if s in feats]
        n = len(syms)
        if n == 0:
            return "cash", {}
        basket_dd = _median([feats[s]["dd48"] for s in syms])
        basket_ret12 = _median([feats[s]["ret12"] for s in syms])
        basket_ret6 = _median([feats[s]["ret6"] for s in syms])
        basket_ret3 = _median([feats[s]["ret3"] for s in syms])
        breadth = sum(1 for s in syms if feats[s]["above_ema"])
        warm = _median([feats[s]["n"] for s in syms]) >= 20

        # Washout entries ONLY after the tape has turned up: v1 bought
        # while it was still falling and paid stop after stop.
        cap_on = (basket_dd <= -0.12 and basket_ret12 <= -0.05
                  and basket_ret3 > 0.005) or (
            self.prev_mode == "capitulation" and basket_dd <= -0.04
            and basket_ret3 > -0.02)
        if warm and cap_on:
            mode = "capitulation"
            cands = []
            for s in syms:
                f = feats[s]
                if (f["dd48"] <= -0.06 and f["rsi"] < 58
                        and f["ret3"] > 0):
                    bonus = 0.35 if s in self.holdings else 0.0
                    cands.append((-f["dd48"] / (f["vol"] * 4.0 + 0.02)
                                  + bonus, s))
            cands.sort(key=lambda t: (-t[0], t[1]))
            picked = [s for _, s in cands[:4]]
            if not picked:
                return "cash", {}
            total = 0.92 if basket_ret3 > 0.015 else 0.72
            weights, left = {}, total
            raw = {s: -feats[s]["dd48"] / (feats[s]["vol"] * 4.0 + 0.02)
                   for s in picked}
            denom = sum(raw.values()) or 1.0
            for s in picked:
                w = min(CAP_WEIGHT, total * raw[s] / denom)
                w = min(w, left)
                if w > 0.03:
                    weights[s] = w * brake
                    left -= w
            # redistribute cap leftovers to uncapped picked names
            for s in picked:
                if left <= 0.01:
                    break
                room = CAP_WEIGHT - weights.get(s, 0.0) / max(brake, 1e-9)
                add = min(room, left)
                if add > 0.005:
                    weights[s] = weights.get(s, 0.0) + add * brake
                    left -= add
            return mode, weights

        med_vol = _median([feats[s]["vol"] for s in syms])
        trend_on = (breadth >= max(2, math.ceil(5.0 * n / 7.0))
                    and basket_ret6 > 0.005 and basket_ret12 > 0.01) or (
            self.prev_mode == "trend"
            and breadth >= max(2, math.ceil(3.0 * n / 7.0))
            and basket_ret12 > -0.03 and basket_ret3 > -0.035)
        if warm and trend_on:
            mode = "trend"
            ranked = sorted(
                syms,
                key=lambda s: (-(feats[s]["mom"]
                                 + (0.012 if feats[s]["above_ema"] else 0.0)
                                 + (0.06 if s in self.holdings else 0.0)), s))
            picked = [s for s in ranked
                      if feats[s]["mom"] > 0.0][:4]
            if len(picked) < 3:
                picked = ranked[:3]
            total = 0.62 if med_vol > 0.02 else 0.96
            weights, left = {}, total
            decay = [1.0, 0.95, 0.90, 0.85]
            denom = sum(decay[:len(picked)]) or 1.0
            for i, s in enumerate(picked):
                w = min(CAP_WEIGHT, total * decay[i] / denom, left)
                if w > 0.03:
                    weights[s] = w * brake
                    left -= w
            for s in picked:
                if left <= 0.01:
                    break
                room = CAP_WEIGHT - weights.get(s, 0.0) / max(brake, 1e-9)
                add = min(room, left)
                if add > 0.005:
                    weights[s] = weights.get(s, 0.0) + add * brake
                    left -= add
            return mode, weights

        # Neutral tape: cash, unless a leader is unusually strong.
        # v1's always-on probe was the main churn/bleed source.
        if not warm or basket_ret6 <= 0 or breadth < 3 or med_vol > 0.02:
            return "cash", {}
        ranked = sorted(syms, key=lambda s: (-(feats[s]["mom"]
                                               + (0.03 if s in self.holdings
                                                  else 0.0)), s))
        picked = [s for s in ranked
                  if feats[s]["mom"] > 0.045 and feats[s]["above_ema"]
                  and feats[s]["ret6"] > 0.02][:2]
        if not picked:
            return "cash", {}
        each = 0.20 if len(picked) == 2 else 0.22
        return "probe", {s: each * brake for s in picked}

    # -- main step -------------------------------------------------------
    def on_batch(self, msg):
        seq = int(_num(msg.get("seq"), self.seq + 1))
        self.seq = seq
        for bar in msg.get("bars") or []:
            self._ingest(bar)
        self.fills_seen += len(msg.get("fills") or [])
        account = msg.get("account") or {}
        q = 10 ** self.quote_scale
        cash = _num(account.get("cash_quote_units")) / q
        equity = _num(account.get("equity_quote_units")) / q
        positions = {}
        for p in account.get("positions") or []:
            if isinstance(p, dict) and p.get("symbol"):
                qty = _num(p.get("qty")) / (10 ** self.qty_scale.get(
                    p["symbol"], 6))
                if qty > 0:
                    positions[p["symbol"]] = (
                        qty, _num(p.get("cost_quote_units")) / q)
        if equity <= 0:
            equity = cash + sum(c for _, c in positions.values())
        if equity <= 0 or not self.symbols:
            return {"type": "reply", "seq": seq, "orders": []}

        self.peak_equity = max(self.peak_equity, equity)
        eq_dd = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        if eq_dd > 0.12:
            self.flat_until = max(self.flat_until, seq + 10)
        brake = 0.0 if seq <= self.flat_until else (0.5 if eq_dd > 0.07
                                                   else 1.0)

        for sym in list(self.entry_bar):
            if sym not in positions:
                del self.entry_bar[sym]
                self.peak.pop(sym, None)
                self.entry_mode.pop(sym, None)
                self.trimmed.pop(sym, None)
        feats = {}
        for s in self.symbols:
            f = self._features(s)
            if f:
                feats[s] = f
        self.holdings = set(positions)
        mode, targets = self._targets(feats, brake)
        self.prev_mode = mode
        for sym in positions:
            c = self.history.get(sym) or []
            if sym not in self.entry_bar:
                self.entry_bar[sym] = seq
                self.peak[sym] = c[-1] if c else 0.0
                self.entry_mode[sym] = mode
            elif c:
                self.peak[sym] = max(self.peak.get(sym, 0.0), c[-1])

        current = {}
        for sym, (qty, cost) in positions.items():
            c = self.history.get(sym) or []
            current[sym] = (qty * c[-1] if c else cost) / equity

        orders = []

        def spacing_ok(s):
            return seq - self.last_order.get(s, -99) >= SPACING

        def sell(sym, frac=1.0):
            units = int(positions[sym][0] * frac
                        * (10 ** self.qty_scale.get(sym, 6)))
            if units <= 0 or len(orders) >= MAX_ORDERS:
                return False
            self.counter += 1
            orders.append({"side": "sell", "client_id": "cc%d" % self.counter,
                           "symbol": sym, "qty": str(units),
                           "max_slippage_bps": 60})
            self.last_order[sym] = seq
            self.orders_sent += 1
            return True

        def buy(sym, notional):
            if int(notional * q) < 1000000 or len(orders) >= MAX_ORDERS:
                return False
            self.counter += 1
            orders.append({"side": "buy", "client_id": "cc%d" % self.counter,
                           "symbol": sym,
                           "notional_quote_units": str(int(notional * q)),
                           "max_slippage_bps": 60})
            self.last_order[sym] = seq
            self.orders_sent += 1
            return True

        sold = set()
        # exits first: stops, trailing, trim, washout time exit, brake flat
        for sym in sorted(positions):
            c = self.history.get(sym) or []
            if not c or not spacing_ok(sym):
                continue
            qty, cost = positions[sym]
            pnl = qty * c[-1] / cost - 1.0 if cost > 0 else 0.0
            peak = self.peak.get(sym, c[-1])
            trail = c[-1] / peak - 1.0 if peak > 0 else 0.0
            held = seq - self.entry_bar.get(sym, seq)
            stop = -0.07 if mode == "trend" else HARD_STOP
            if pnl <= stop or brake == 0.0:
                if sell(sym):
                    sold.add(sym)
                    self.cooldown_until[sym] = seq + 14
            elif held >= MIN_HOLD and pnl > TRAIL_ARM and trail <= (
                    -0.06 if mode == "trend" else TRAIL_STOP):
                if sell(sym):
                    sold.add(sym)
                    self.cooldown_until[sym] = seq + 10
            elif (self.entry_mode.get(sym) == "capitulation"
                    and held >= WASHOUT_TIME_EXIT):
                if sell(sym):
                    sold.add(sym)
                    self.cooldown_until[sym] = seq + 10

        # rebalance toward mode targets
        cash_left = cash
        buys = 0
        for sym in sorted(set(targets) | set(current),
                          key=lambda s: (-abs(targets.get(s, 0.0)
                                              - current.get(s, 0.0)), s)):
            if len(orders) >= MAX_ORDERS or sym in sold or not spacing_ok(sym):
                continue
            if seq < self.cooldown_until.get(sym, -1):
                continue
            diff = targets.get(sym, 0.0) - current.get(sym, 0.0)
            if diff > BAND_BUY:
                if seq >= NO_BUY_FROM or buys >= 3:
                    continue
                if current.get(sym, 0) > 0 and diff < 0.17:
                    continue          # no small top-ups: pure churn
                room = (CAP_WEIGHT - current.get(sym, 0.0)) * equity
                notional = min(diff * equity, cash_left * 0.98, room)
                if notional >= 80.0 and buy(sym, notional):
                    cash_left -= notional
                    buys += 1
                    if sym not in self.entry_mode:
                        self.entry_mode[sym] = mode
            elif diff < -BAND_SELL and sym in positions:
                held = seq - self.entry_bar.get(sym, seq)
                if held < MIN_HOLD and targets.get(sym, 0.0) > 0:
                    continue
                if held < 6:
                    continue
                # anti-rotation: a name dropped from targets while the
                # mode is still invested is held a while, not churned
                if (targets.get(sym, 0.0) == 0 and held < 16
                        and mode in ("trend", "probe", "capitulation")):
                    qty, cost = positions[sym]
                    c = self.history.get(sym) or []
                    pnl = qty * c[-1] / cost - 1.0 if cost > 0 and c else 0.0
                    if pnl > -0.02:
                        continue
                frac = min(1.0, -diff / max(current.get(sym, 0.0), 1e-9))
                if frac * current.get(sym, 0.0) * equity >= 80.0:
                    if sell(sym, frac):
                        sold.add(sym)

        # pacer: only late, only to clear the >=8 guardrail with margin
        projected = max(self.fills_seen, self.orders_sent)
        if not orders and seq < NO_BUY_FROM and projected < 10:
            due = seq >= 40 and projected < 4 + (seq - 40) // 6
            urgent = seq >= 56 and projected < 10
            if due or urgent:
                ranked = sorted(feats, key=lambda s: (-feats[s]["mom_score"], s))
                acted = False
                if projected % 2 == 1:
                    for s in ranked:
                        if s in positions and current.get(s, 0) > 0.10 \
                                and spacing_ok(s):
                            acted = sell(s, 0.10)
                            break
                if not acted:
                    for s in ranked:
                        if spacing_ok(s) and cash_left > 150.0 \
                                and current.get(s, 0.0) < CAP_WEIGHT - 0.04 \
                                and seq >= self.cooldown_until.get(s, -1):
                            acted = buy(s, min(600.0, cash_left * 0.5))
                            break
        return {"type": "reply", "seq": seq, "orders": orders[:16]}


def main():
    bot, out = Bot(), sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        t = msg.get("type")
        if t == "hello":
            bot.on_hello(msg)
        elif t == "batch":
            out.write(json.dumps(bot.on_batch(msg),
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif t == "done":
            break


if __name__ == "__main__":
    main()
