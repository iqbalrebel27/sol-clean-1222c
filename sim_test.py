#!/usr/bin/env python3
"""Multi-regime sim for Capitulation Clock via the real NDJSON protocol.
Fill at next bar open (= prev close, small gap), fee 10bps + slip 5bps,
weight cap 25% enforced (reject), flatten at end. Determinism checked."""
import json, math, random, subprocess, sys, zlib

SYMS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
BASE = [1.2, 180.0, 0.9, 4.0, 190.0, 3400.0, 2.1]
BETA = [1.5, 0.95, 1.45, 1.25, 1.0, 0.85, 1.4]
VOL = [0.022, 0.011, 0.021, 0.017, 0.012, 0.010, 0.020]


def gen(regime, seed, warm=72, live=72):
    rng = random.Random(zlib.crc32(("%s/%d" % (regime, seed)).encode()))
    prices = {s: [BASE[i]] for i, s in enumerate(SYMS)}

    def drift(t, total):
        x = t / max(total - 1, 1)
        if regime == "up": return 0.0045
        if regime == "slow_up": return 0.0018
        if regime == "down": return -0.0040
        if regime == "chop": return 0.004 * math.sin(t / 5.0)
        if regime == "flat": return 0.0
        if regime == "volatile": return 0.006 * math.sin(t / 3.0)
        if regime == "crash_rebound":
            return -0.010 if x < 0.45 else 0.009
        if regime == "melt_dump":
            return 0.008 if x < 0.5 else -0.010
        if regime == "capitulation":
            # warmup+early live washout, then violent rebound
            return -0.008 if x < 0.55 else 0.011
        if regime == "falling_knife":
            return -0.007 if x < 0.8 else 0.002
        return 0.0

    total = warm + live
    for t in range(1, total):
        mkt = drift(t, total) + rng.gauss(0, 0.008)
        for i, s in enumerate(SYMS):
            r = BETA[i] * mkt + rng.gauss(0, VOL[i] * 0.55)
            prices[s].append(prices[s][-1] * math.exp(r))
    return prices, warm


def run_bot(prices, warm, reject_first=False):
    live = len(prices[SYMS[0]]) - warm
    proc = subprocess.Popen([sys.executable, "main.py"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True)
    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n"); proc.stdin.flush()
    send({"type": "hello", "quote_scale": 6, "capital": {"quote_scale": 6},
          "symbols": [{"symbol": s, "price_scale": 6, "qty_scale": 6}
                      for s in SYMS],
          "warmup_bars": [{"symbol": s, "c": str(int(prices[s][t] * 1e6))}
                          for t in range(warm) for s in SYMS]})
    cash, pos, cost = 10000.0, {}, {}
    fills, pending, log = [], [], []
    rejected = [False]
    peak, maxdd, trades = 10000.0, 0.0, 0
    for seq in range(live):
        t = warm + seq
        # fill pending at this bar open (= price[t], prev close approx)
        new_fills = []
        for o in pending:
            s = o["symbol"]; px = prices[s][t] * (1.0005 if o["side"] == "buy" else 0.9995)
            if reject_first and not rejected[0]:
                rejected[0] = True
                continue
            if o["side"] == "buy":
                notional = int(o["notional_quote_units"]) / 1e6
                eq = cash + sum(pos.get(x, 0) * prices[x][t] for x in SYMS)
                if pos.get(s, 0) * px + notional > 0.25 * eq + 1:
                    continue
                notional = min(notional, cash / 1.001)
                if notional < 1: continue
                qty = notional * 0.999 / px
                cash -= notional
                pos[s] = pos.get(s, 0) + qty
                cost[s] = cost.get(s, 0) + notional
            else:
                qty = min(int(o["qty"]) / 1e6, pos.get(s, 0))
                if qty <= 0: continue
                proceeds = qty * px * 0.999
                frac = qty / pos[s] if pos[s] else 0
                cost[s] = cost.get(s, 0) * (1 - frac)
                pos[s] -= qty
                cash += proceeds
                if pos[s] < 1e-12: pos.pop(s, None); cost.pop(s, None)
            trades += 1
            new_fills.append({"symbol": s, "side": o["side"]})
        pending = []
        eq = cash + sum(pos.get(x, 0) * prices[x][t] for x in SYMS)
        peak = max(peak, eq); maxdd = max(maxdd, 1 - eq / peak)
        send({"type": "batch", "seq": seq,
              "bars": [{"symbol": s, "c": str(int(prices[s][t] * 1e6))}
                       for s in SYMS],
              "fills": new_fills,
              "account": {"cash_quote_units": str(int(cash * 1e6)),
                          "equity_quote_units": str(int(eq * 1e6)),
                          "positions": [{"symbol": s,
                                         "qty": str(int(pos[s] * 1e6)),
                                         "cost_quote_units": str(int(cost.get(s, 0) * 1e6))}
                                        for s in pos]}})
        line = proc.stdout.readline()
        assert line, "no reply seq %d" % seq
        log.append(line)
        reply = json.loads(line)
        assert reply["seq"] == seq and len(reply["orders"]) <= 16
        pending = reply["orders"]
    send({"type": "done"})
    proc.stdin.close(); proc.wait(timeout=10)
    assert proc.returncode == 0, proc.returncode
    final = cash + sum(pos.get(x, 0) * prices[x][-1] * 0.9985 for x in SYMS)
    bh = 10000.0 * sum(prices[s][-1] / prices[s][warm] for s in SYMS) / len(SYMS)
    return {"pnl": final - 10000, "bh": bh - 10000, "trades": trades,
            "maxdd": maxdd, "log": "".join(log)}


def main():
    regimes = ["up", "slow_up", "down", "chop", "flat", "volatile",
               "crash_rebound", "melt_dump", "capitulation", "falling_knife"]
    wins = total = 0
    worst_dd, min_trades = 0.0, 999
    for regime in regimes:
        rows = []
        for seed in range(4):
            prices, warm = gen(regime, seed)
            r = run_bot(prices, warm)
            r2 = run_bot(prices, warm)
            assert r["log"] == r2["log"], "nondeterministic " + regime
            rows.append(r); total += 1
            wins += 1 if r["pnl"] > r["bh"] else 0
            worst_dd = max(worst_dd, r["maxdd"])
            min_trades = min(min_trades, r["trades"])
            assert r["trades"] >= 8, (regime, seed, r["trades"])
            assert r["maxdd"] <= 0.25, (regime, seed, r["maxdd"])
        print("%-15s pnl %8.0f  bh %8.0f  beat %d/4  trades %s  dd %.1f%%" % (
            regime, sum(x["pnl"] for x in rows) / 4,
            sum(x["bh"] for x in rows) / 4,
            sum(1 for x in rows if x["pnl"] > x["bh"]),
            [x["trades"] for x in rows],
            100 * max(x["maxdd"] for x in rows)))
    # reject-first + edge cases
    prices, warm = gen("chop", 99)
    r = run_bot(prices, warm, reject_first=True)
    print("reject-first trades", r["trades"], "pnl %.0f" % r["pnl"])
    assert r["trades"] >= 8
    p = subprocess.run([sys.executable, "main.py"], input=(
        "not json\n\n{\"type\":\"hello\",\"symbols\":[]}\n"
        "{\"type\":\"batch\",\"seq\":0,\"bars\":[],\"account\":{}}\n"
        "{\"type\":\"batch\",\"seq\":1,\"bars\":[{\"symbol\":\"SOL\",\"c\":\"0\"}],"
        "\"account\":{\"cash_quote_units\":\"10000000000\","
        "\"equity_quote_units\":\"10000000000\",\"positions\":[]}}\n"
        "{\"type\":\"done\"}\n"), capture_output=True, text=True, timeout=10)
    print("edge exit", p.returncode, "replies", len(p.stdout.strip().splitlines()))
    assert p.returncode == 0 and len(p.stdout.strip().splitlines()) == 2
    print("TOTAL beat %d/%d worstDD %.1f%% minTrades %d" % (
        wins, total, 100 * worst_dd, min_trades))
    print("SIM OK")


if __name__ == "__main__":
    main()
