#!/usr/bin/env python3
"""Backtest for the BTC Ledger bot: replays the practice dataset through the bot exactly
as the house harness would, per RULES.txt (competition.yaml / btc-ledger/v1).

- Input lines: one per asset per 15-min step, order ETH, SOL, RAY, built from the kit's
  practice candles (Dec 1 00:15Z - Dec 4 00:00Z, 288 steps). BTC-quoted prices in pBTC:
  price = asset_USD * 10^12 // BTC_USD; high = asset_high / BTC_low widened to include
  open/close; low = asset_low / BTC_high widened to include open/close.
- Fills: an order decided at step s fills at the asset's open at step s+1, in decision
  order, before step s+1's first line. Buy spend = floor(E*N/100) fixed at decision time;
  qty = floor(floor(spend*9970/10000) * 10^12 / open). Sell qty fixed at decision time
  from E and latest close (capped at the position); proceeds =
  floor(qty*open/10^12 * 9970/10000). 0.3% fee on every fill.
- Score: equity curve e_0 = 1 BTC, then total holdings at each step's closes, then F
  (all positions closed at latest close, 0.3% fee). Worst drawdown D = max (peak-e)/peak.
  score = floor(F * e_w / peak_w) pBTC where w minimises e/peak. At least 1 filled trade
  is required for a prize (a pure hold scores 1 BTC but takes no place).
- Also checks determinism: the bot is run twice on the same input; both decision logs
  must be byte-identical (the grader runs every entry twice and requires a match).

Usage: python3 backtest.py [bot_path] [dataset_dir]
Defaults: bot = ./main.py, dataset = the kit's dataset/ dir.
"""
import gzip
import json
import subprocess
import sys

SCALE = 10 ** 12
FEE_NUM = 9970
FEE_DEN = 10000
START = 10 ** 12
ASSETS = ("ETH", "SOL", "RAY")
STEP_MS = 15 * 60_000


def load_series(path):
    rows = []
    with gzip.open(path, "rt") as f:
        for line in f:
            r = json.loads(line)
            rows.append({k: int(v) if k in "ohlc" else v for k, v in r.items()})
    return rows


def build_lines(dataset_dir):
    """Return (lines, opens) where lines is a list of steps; each step is a list of
    (asset, line_dict) in ETH, SOL, RAY order; opens[step][asset] = open price (pBTC)."""
    btc = load_series(dataset_dir + "/candles/BTC.ndjson.gz")
    series = {a: load_series(dataset_dir + f"/candles/{a}.ndjson.gz") for a in ASSETS}
    n = len(btc)
    steps = []
    opens = []
    for i in range(n):
        t = btc[i]["t"]
        step_lines = []
        step_opens = {}
        for a in ASSETS:
            s = series[a][i]
            o = s["o"] * SCALE // btc[i]["o"]
            c = s["c"] * SCALE // btc[i]["c"]
            hi = max(s["h"] * SCALE // btc[i]["l"], o, c)
            lo = min(s["l"] * SCALE // btc[i]["h"], o, c)
            step_lines.append((a, {"asset": a, "t": t, "open": str(o), "high": str(hi),
                                   "low": str(lo), "close": str(c), "volume": "0"}))
            step_opens[a] = o
        steps.append(step_lines)
        opens.append(step_opens)
    return steps, opens, btc


def run_bot(bot_path, steps):
    """Feed the steps to the bot (one line in -> one decision out, lockstep). Returns the
    list of decision dicts, in the same order as the input lines, plus the raw log."""
    inp = "".join(json.dumps(line, separators=(",", ":")) + "\n"
                  for step in steps for _, line in step)
    p = subprocess.run([sys.executable, "-P", "-s", bot_path],
                       input=inp.encode(), capture_output=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError(f"bot exited {p.returncode}: {p.stderr.decode()[:2000]}")
    if p.stderr:
        sys.stderr.write(f"[bot stderr {len(p.stderr)} bytes] "
                         f"{p.stderr.decode(errors='replace')[:500]}\n")
    out_lines = p.stdout.decode().splitlines()
    n_in = sum(len(s) for s in steps)
    if len(out_lines) != n_in:
        raise RuntimeError(f"bot answered {len(out_lines)} lines for {n_in} input lines")
    decisions = []
    for raw in out_lines:
        try:
            d = json.loads(raw)
        except ValueError:
            d = {"action": "hold"}
        decisions.append(d if isinstance(d, dict) else {"action": "hold"})
    return decisions, p.stdout


def simulate(bot_path, dataset_dir, label):
    steps, opens, btc = build_lines(dataset_dir)
    decisions, raw_log = run_bot(bot_path, steps)
    # Determinism: run the bot a second time; the decision log must be byte-identical.
    _, raw_log2 = run_bot(bot_path, steps)
    deterministic = raw_log == raw_log2

    cash = START
    qty = {a: 0 for a in ASSETS}          # units held, in 10^-12 units
    latest_close = {}                     # asset -> latest close (pBTC)
    pending = []                          # (asset, side, spend_or_qty, t_decided)
    equity_curve = [START]
    filled_trades = 0
    fills = []                            # (step, asset, side, qty/spend, price)
    rejects = []                          # (step, asset, side, reason)
    di = 0                                # index into decisions
    for si, step_lines in enumerate(steps):
        # Fills for orders decided at the previous step, at this step's opens, in order.
        if pending:
            for (a, side, val, tdec) in pending:
                o = opens[si][a]
                if side == "buy":
                    spend = val
                    q = (spend * FEE_NUM // FEE_DEN) * SCALE // o
                    if q <= 0:
                        rejects.append((si, a, "buy", "zero_qty"))
                        continue
                    cash -= spend
                    qty[a] += q
                    fills.append((si, a, "buy", q, o))
                    filled_trades += 1
                else:
                    q = val
                    if q <= 0 or qty[a] <= 0:
                        rejects.append((si, a, "sell", "no_position_or_zero"))
                        continue
                    q = min(q, qty[a])
                    proceeds = q * o // SCALE * FEE_NUM // FEE_DEN
                    cash += proceeds
                    qty[a] -= q
                    fills.append((si, a, "sell", q, o))
                    filled_trades += 1
            pending = []
        # Feed this step's lines, one decision each.
        for (a, line) in step_lines:
            latest_close[a] = int(line["close"])
            d = decisions[di]
            di += 1
            action = d.get("action")
            if action not in ("buy", "sell"):
                continue
            pct = d.get("pct")
            if type(pct) is not int or not (20 <= pct <= 100):
                continue  # malformed -> hold
            # Total holdings E as of this line: cash + positions at latest closes.
            e = cash + sum(qty[x] * latest_close[x] // SCALE for x in ASSETS
                           if qty[x] and x in latest_close)
            if action == "buy":
                spend = e * pct // 100
                reserved = sum(v for (pa, ps, v, _) in pending if ps == "buy")
                if spend > cash - reserved:
                    rejects.append((si, a, "buy", "insufficient_btc"))
                    continue
                pending.append((a, "buy", spend, line["t"]))
            else:
                amt = e * pct // 100 * SCALE // latest_close[a]
                if amt <= 0 or qty[a] <= 0:
                    rejects.append((si, a, "sell", "no_position_or_zero"))
                    continue
                pending.append((a, "sell", min(amt, qty[a]), line["t"]))
        # Equity at this step's closes.
        eq = cash + sum(qty[x] * latest_close[x] // SCALE for x in ASSETS
                        if qty[x] and x in latest_close)
        equity_curve.append(eq)
    # End: close every remaining position at its latest close, 0.3% fee each.
    final = cash
    for a in ASSETS:
        if qty[a]:
            final += qty[a] * latest_close[a] // SCALE * FEE_NUM // FEE_DEN
    equity_curve.append(final)
    # Score: worst drawdown over the curve; score = F * e_w // peak_w.
    peak = equity_curve[0]
    worst_ratio_num = equity_curve[0]  # e_w
    worst_ratio_den = 1                # peak_w
    peak_w = equity_curve[0]
    e_w = equity_curve[0]
    for e in equity_curve:
        if e > peak:
            peak = e
        # compare e/peak with the current worst e_w/peak_w
        if e * worst_ratio_den < worst_ratio_num * peak:
            worst_ratio_num, worst_ratio_den = e, peak
            e_w, peak_w = e, peak
    score = final * e_w // peak_w
    dd_ppm = (peak_w - e_w) * 1000000 // peak_w
    return {
        "label": label,
        "steps": len(steps),
        "deterministic": deterministic,
        "filled_trades": filled_trades,
        "fills": fills,
        "rejects": rejects,
        "final_pbtc": final,
        "final_btc": final / 1e12,
        "drawdown_ppm": dd_ppm,
        "drawdown_pct": dd_ppm / 10000,
        "score_pbtc": score,
        "score_btc": score / 1e12,
        "peak_equity_btc": max(equity_curve) / 1e12,
        "equity_curve": equity_curve,
    }


def fmt(r):
    lines = [
        f"== {r['label']} ==",
        f"steps: {r['steps']}  deterministic (2 runs identical): {r['deterministic']}",
        f"filled trades: {r['filled_trades']}  (needs >= 1 for a prize)",
        f"final BTC: {r['final_btc']:.9f}",
        f"peak equity BTC: {r['peak_equity_btc']:.9f}",
        f"worst drawdown: {r['drawdown_pct']:.4f}%  ({r['drawdown_ppm']} ppm)",
        f"SCORE (final x (1-drawdown)): {r['score_btc']:.9f} BTC  ({r['score_pbtc']} pBTC)",
        f"rejected orders: {len(r['rejects'])}",
    ]
    for (si, a, side, qty, price) in r["fills"]:
        lines.append(f"  fill step {si:3d} {side} {a} qty={qty} open={price}")
    for (si, a, side, why) in r["rejects"]:
        lines.append(f"  REJECT step {si:3d} {side} {a}: {why}")
    return "\n".join(lines)


if __name__ == "__main__":
    bot = sys.argv[1] if len(sys.argv) > 1 else "./main.py"
    ds = sys.argv[2] if len(sys.argv) > 2 else (
        "/home/hatch/workspace/makefun-btc-ledger/"
        "u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4-kit/dataset")
    res = simulate(bot, ds, f"bot: {bot}")
    print(fmt(res))
