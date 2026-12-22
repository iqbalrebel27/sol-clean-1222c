#!/usr/bin/env python3
"""Capitulation Clock — hourly Solana basket paper bot (7 symbols).

Protocol: agent-fun/bars-replay/v1 NDJSON over stdin/stdout.
Causal, deterministic, stdlib only; no network, clock, or randomness.

One basket regime clock picks exactly one of three modes each bar:
  CAPITULATION  basket median drawdown from its 48h high is deep:
                buy the most dislocated names per unit of volatility
                (RSI washed out, tape no longer falling) in size.
  TREND         breadth is broad and the basket is rising: hold the
                top-momentum names near full weight so beta can beat
                buy-and-hold.
  PROBE         neutral tape: a small stake in the two strongest names.
Otherwise cash. Exits: hard stop, trailing stop after a real gain, a
one-third trim into strength, a time exit for washout entries, and an
equity drawdown brake. Spacing/cooldowns ration churn; a pacer keeps
the trade count above the guardrail; no new buys near the close.
"""
import json
import math
import sys

CAP_WEIGHT = 0.235        # per-name cap (harness cap is 25%)
MAX_ORDERS = 12
SPACING = 4               # bars between orders in one symbol
MIN_HOLD = 4
HARD_STOP = -0.06
TRAIL_ARM = 0.05          # trailing arms after +5%
TRAIL_STOP = -0.055
TRIM_AT = 0.09            # trim one third at +9%
WASHOUT_TIME_EXIT = 30    # bars
NO_BUY_FROM = 66
BAND_BUY = 0.07
BAND_SELL = 0.10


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
        basket_ret3 = _median([feats[s]["ret3"] for s in syms])
        breadth = sum(1 for s in syms if feats[s]["above_ema"])
        warm = _median([feats[s]["n"] for s in syms]) >= 20

        cap_on = (basket_dd <= -0.08 and basket_ret12 <= -0.035) or (
            self.prev_mode == "capitulation" and basket_dd <= -0.055
            and basket_ret12 <= -0.01)
        if warm and cap_on:
            mode = "capitulation"
            cands = []
            for s in syms:
                f = feats[s]
                tape_ok = f["ret3"] > -0.004 or _ret(
                    self.history.get(s) or [], 1) > 0
                rsi_cap = 55 if basket_ret3 > 0 else 45
                if f["dd48"] <= -0.055 and f["rsi"] < rsi_cap and tape_ok:
                    # dislocation per unit vol: cheap, not just wild;
                    # incumbents get a stickiness bonus anti-rotation
                    bonus = 0.35 if s in self.holdings else 0.0
                    cands.append((-f["dd48"] / (f["vol"] * 4.0 + 0.02)
                                  + bonus, s))
            cands.sort(key=lambda t: (-t[0], t[1]))
            picked = [s for _, s in cands[:5]]
            if not picked:
                # still falling everywhere: a small probe in the
                # least-broken names, full size waits for the tape
                ranked = sorted(syms, key=lambda s: (-feats[s]["mom_score"], s))
                return mode, {s: 0.10 * brake for s in ranked[:2]}
            total = 0.95 if basket_ret3 > 0.005 else 0.70
            if basket_ret3 < -0.03:
                total = 0.30          # knife still dropping: stage in
            elif basket_ret3 < -0.012:
                total = 0.45
            elif basket_ret3 < 0:
                total = 0.55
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

        trend_on = (breadth >= max(2, math.ceil(5.0 * n / 7.0))
                    and basket_ret12 > 0) or (
            self.prev_mode == "trend"
            and breadth >= max(2, math.ceil(4.0 * n / 7.0))
            and basket_ret12 > -0.015)
        if warm and trend_on:
            mode = "trend"
            ranked = sorted(
                syms,
                key=lambda s: (-(feats[s]["mom"]
                                 + (0.012 if feats[s]["above_ema"] else 0.0)
                                 + (0.018 if s in self.holdings else 0.0)), s))
            picked = [s for s in ranked
                      if feats[s]["mom"] > -0.01][:5]
            if len(picked) < 3:
                picked = ranked[:4]
            total, weights, left = 0.98, {}, 0.98
            decay = [1.0, 0.92, 0.84, 0.76, 0.68]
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

        # neutral: probe the two strongest unless the tape is cold
        ranked = sorted(syms, key=lambda s: (-(feats[s]["mom"]
                                               + (0.025 if s in self.holdings
                                                  else 0.0)), s))
        cold = warm and (breadth <= max(1, n // 4) and basket_ret12 < -0.02
                         or breadth < 3)
        if cold:
            return "cash", {}
        picked = [s for s in ranked if feats[s]["mom"] > 0.0][:2]
        if not picked:
            return "cash", {}
        each = 0.15 if len(picked) == 2 else 0.18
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
        if eq_dd > 0.16:
            self.flat_until = max(self.flat_until, seq + 8)
        brake = 0.0 if seq <= self.flat_until else (0.5 if eq_dd > 0.10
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
            if pnl <= HARD_STOP or brake == 0.0:
                if sell(sym):
                    sold.add(sym)
                    self.cooldown_until[sym] = seq + 8
            elif held >= MIN_HOLD and pnl > TRAIL_ARM and trail <= (
                    -0.085 if mode == "trend" else TRAIL_STOP):
                if sell(sym):
                    sold.add(sym)
                    self.cooldown_until[sym] = seq + 6
            elif (self.entry_mode.get(sym) == "capitulation"
                    and held >= WASHOUT_TIME_EXIT):
                if sell(sym):
                    sold.add(sym)
                    self.cooldown_until[sym] = seq + 6
            elif pnl >= TRIM_AT and not self.trimmed.get(sym) \
                    and held >= MIN_HOLD and mode != "trend":
                if sell(sym, 1.0 / 3.0):
                    self.trimmed[sym] = True
                    sold.add(sym)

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
                if seq % 2 == 1 and diff < 0.14 and current.get(sym, 0) > 0:
                    continue          # top-ups on alternate bars only
                room = (CAP_WEIGHT - current.get(sym, 0.0)) * equity
                notional = min(diff * equity, cash_left * 0.98, room)
                if notional >= 80.0 and buy(sym, notional):
                    cash_left -= notional
                    buys += 1
                    if sym not in self.entry_mode:
                        self.entry_mode[sym] = mode
            elif diff < -BAND_SELL and sym in positions:
                held = seq - self.entry_bar.get(sym, seq)
                if held < 8 and targets.get(sym, 0.0) > 0:
                    continue
                if held < 5 and mode == "probe":
                    continue
                frac = min(1.0, -diff / max(current.get(sym, 0.0), 1e-9))
                if frac * current.get(sym, 0.0) * equity >= 80.0:
                    if sell(sym, frac):
                        sold.add(sym)

        # pacer: guarantee >=10 trades without churning a working book
        projected = max(self.fills_seen, self.orders_sent)
        if not orders and seq < NO_BUY_FROM and projected < 10:
            due = seq >= 26 and projected < 4 + (seq - 26) // 4
            urgent = seq >= 54 and projected < 10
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
