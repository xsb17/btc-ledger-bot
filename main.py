# BTC Ledger bot for the make.fun bounty
# "BTC Ledger: Trade 14 Assets, Keep the Most BTC"
# (slug: u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
#
# Protocol (agent-fun/btc-ledger/v1), one JSON object per line each way, nothing else:
#   - In: one closed 15-minute candle per line, quoted in BTC, in the order ETH, SOL, RAY:
#       {"asset":"ETH","t":<close, ms since epoch>,"open":"...","high":"...","low":"...","close":"...","volume":"0"}
#     Prices are decimal integer strings in pBTC (10^-12 BTC) per whole unit; volume is always "0".
#     BTC's own line is never sent. An asset with no recorded candle at a step gets no line.
#   - Out: exactly one decision per input line, for that line's asset, written and flushed before
#     the next line is read:
#       {"action":"hold"}  |  {"action":"buy","pct":N}  |  {"action":"sell","pct":N}  (N whole, 20..100)
#     Any other answer counts as a hold. Read lines until end of input, then exit.
#
# What the bot keeps of the rules (the harness sends NO balance/position info, so the bot tracks
# its own state and infers fills exactly as the house momentum baseline does):
#   - An order decided on an asset's line fills at the open of that asset's next candle, the next
#     step's (t + 15 minutes). When the asset's next line closes at exactly t + 15 minutes the order
#     filled; when the next line is later the order was rejected (no_candle) and nothing changed.
#     An order on the last step never fills.
#   - Buy N: spend = floor(E * N / 100) of total holdings E; fills at next open with a 0.3% fee:
#     qty = floor(floor(spend * 9970 / 10000) * 10^12 / open); cash falls by the spend at the fill.
#   - Sell 100: the whole position; proceeds = floor(qty * open / 10^12 * 9970 / 10000).
#   - All prices are Python integers (pBTC); no float ever touches a price or an amount.
#   - Deterministic: no randomness, no time, no network, stdlib only.
#
# Strategy (see STRATEGY.md for the plain-language version):
#   12-step fast MA vs 48-step slow MA + 24-step momentum, one coin at a time, strongest signal
#   wins, 20% default / 40% on top-quartile momentum, hard risk gates on drawdown, stop-loss and
#   trailing take-profit, warm-up, trade cap, losing-trade cooldown, forced entry if still flat
#   by step 240, and a close-everything window for the last 12 steps.
#
# Laid out like an entrant's repository: the grader runs `python3 -P -s /bot/main.py`
# with this directory mounted at /bot.

import json
import sys

STEP_MS = 15 * 60_000
SCALE = 10 ** 12            # pBTC per BTC; also 10^-12 units per whole asset unit
FEE_NUM = 9970              # 0.3% fee: keep 9970/10000 of the value
FEE_DEN = 10000
START_PBTC = 10 ** 12       # 1 BTC

ASSETS = ("ETH", "SOL", "RAY")

# --- strategy parameters (see STRATEGY.md) ---
WARMUP_STEPS = 48           # no trades before this step (0-based step index)
FAST_N = 12
SLOW_N = 48
MOM_N = 24
VOL_LO_PPM = 5000           # 0.5%: 24-step range below this = dead market, no entry
VOL_HI_PPM = 150000         # 15%: 24-step range above this = wild market, no entry
BUY_PCT = 20
STRONG_PCT = 40
STRONG_MIN_SAMPLES = 96     # per-asset momentum samples before the 40% tier unlocks
STRONG_PCTILE = 75          # momentum must be at or above this percentile of its own history
DD_TIER_PPM = 30000         # 40% tier needs drawdown < 3%
DD_LIMIT_PPM = 50000        # drawdown > 5%: 20% tier only
DD_STOP_PPM = 80000         # drawdown > 8%: no new opens at all
STOP_PPM = 40000            # per-trade stop-loss: -4% vs cost
FORCED_STOP_PPM = 20000     # forced entry uses a tight -2% stop
TRAIL_ARM_PPM = 60000       # trailing take-profit arms at +6% floating profit
TRAIL_BACK_PPM = 20000      # ... then exits on a 2% retrace from the peak close
MAX_TRADES = 12             # cap on filled orders; applies to opens, never to closes
COOLDOWN_STEPS = 12         # no new opens for this many steps after a losing trade
FORCE_STEP = 240            # if still 0 filled trades by this step, force one 20% open
LAST_CLOSE_STEPS = 12       # last 12 steps: close everything, no new opens
TOTAL_STEPS = 288

HOLD = {"action": "hold"}


class AssetState:
    """One asset's view: price history, inferred position, pending order, momentum samples."""

    def __init__(self):
        self.opens = []          # int pBTC per unit
        self.highs = []
        self.lows = []
        self.closes = []
        self.held = False        # inferred: we hold a position in this asset
        self.pending = None      # (side, t, spend_pbtc, pct) decided, not yet confirmed
        self.qty = 0             # units held, in 10^-12 units
        self.cost = 0            # fill open of the current position, pBTC per unit
        self.spend = 0           # pBTC spent on the current position (its cost basis)
        self.pos_peak = 0        # highest close since entry (trailing take-profit)
        self.armed = False       # trailing take-profit armed (+6% reached)
        self.stop_ppm = STOP_PPM  # stop-loss for the current position
        self.mom_hist = []       # momentum strength samples, ppm (one per step, earliest first)


state = {a: AssetState() for a in ASSETS}
latest_close = {}               # asset -> latest close seen (pBTC per unit)
seen_lines = set()              # (asset, t) already answered (duplicates -> hold)

cash = START_PBTC               # BTC balance, pBTC
peak_equity = START_PBTC        # highest total holdings seen
equity = START_PBTC             # current total holdings estimate, pBTC
step = 0                        # 0-based step index (distinct t values seen)
last_t = None                   # t of the current step
trades_filled = 0               # filled orders (buys + sells), the harness's count
cooldown_until = 0              # no new opens before this step
forced_done = False             # the step>=240 forced entry has been decided
target = None                   # asset with the strongest long signal (last completed step)
forced_target = None            # asset picked for the forced entry (last completed step)


def total_holdings():
    """E: BTC balance plus every position valued at its latest close, no fee."""
    e = cash
    for a in ASSETS:
        q = state[a].qty
        if q and a in latest_close:
            e += q * latest_close[a] // SCALE
    return e


def drawdown_ppm():
    """Current drawdown vs peak equity, in millionths (integer)."""
    if peak_equity <= 0:
        return 0
    return (peak_equity - equity) * 1000000 // peak_equity


def ma_gt(closes, fast_n, slow_n):
    """True when the fast MA is above the slow MA, compared exactly (cross-multiplied)."""
    if len(closes) < slow_n:
        return False
    fast_sum = sum(closes[-fast_n:])
    slow_sum = sum(closes[-slow_n:])
    return fast_sum * slow_n > slow_sum * fast_n


def momentum_ppm(closes):
    """24-step momentum in millionths: (close - close_24_ago) / close_24_ago, or None."""
    if len(closes) <= MOM_N:
        return None
    c = closes[-1]
    c0 = closes[-1 - MOM_N]
    return (c - c0) * 1000000 // c0


def range_ppm(a):
    """24-step price range in millionths of the current close, or None."""
    st = state[a]
    if len(st.closes) < MOM_N:
        return None
    hi = max(st.highs[-MOM_N:])
    lo = min(st.lows[-MOM_N:])
    return (hi - lo) * 1000000 // st.closes[-1]


def long_signal(a):
    """True when this asset shows a long entry signal on its latest candle."""
    st = state[a]
    if len(st.closes) < SLOW_N:
        return False
    if not ma_gt(st.closes, FAST_N, SLOW_N):
        return False
    m = momentum_ppm(st.closes)
    if m is None or m <= 0:
        return False
    r = range_ppm(a)
    if r is None or r < VOL_LO_PPM or r > VOL_HI_PPM:
        return False
    return True


def recompute_targets():
    """After a step completes, pick the strongest long signal (and the forced-entry pick).

    Target = the signaling asset with the highest momentum strength; ties go to the lowest
    24-step range. The forced pick is the highest momentum strength regardless of signal.
    Both are computed from data through the last completed step only.
    """
    global target, forced_target
    best = None       # (strength, -range, asset)
    forced = None     # (strength, -range, asset)
    for a in ASSETS:
        st = state[a]
        m = momentum_ppm(st.closes)
        if m is None:
            continue
        r = range_ppm(a)
        r = 0 if r is None else r
        cand = (m, -r, a)
        if forced is None or cand > forced:
            forced = cand
        if long_signal(a):
            if best is None or cand > best:
                best = cand
    target = best[2] if best else None
    forced_target = forced[2] if forced else None


def apply_fill(a, t, open_):
    """Infer whether the pending order on asset a filled at this candle's open.

    Called on the asset's next line: filled only when this line is exactly one step after
    the decision; otherwise the order was rejected (no candle at the next step).
    Returns True when a fill was applied.
    """
    global cash, trades_filled, cooldown_until
    st = state[a]
    pending = st.pending
    st.pending = None
    if pending is None:
        return False
    side, pt, spend, pct = pending
    if t != pt + STEP_MS:
        return False  # rejected: the asset had no candle at the next step
    if side == "buy":
        qty = (spend * FEE_NUM // FEE_DEN) * SCALE // open_
        if qty <= 0:
            return False  # rejected at the fill: zero quantity
        cash -= spend
        st.qty = qty
        st.cost = open_
        st.spend = spend
        st.pos_peak = open_
        st.armed = False
        st.held = True
    else:  # sell 100: the whole position
        if st.qty <= 0:
            return False  # rejected: nothing left to sell
        proceeds = st.qty * open_ // SCALE * FEE_NUM // FEE_DEN
        if proceeds < st.spend:
            cooldown_until = step + COOLDOWN_STEPS  # losing trade: cool down
        cash += proceeds
        st.qty = 0
        st.cost = 0
        st.spend = 0
        st.pos_peak = 0
        st.armed = False
        st.held = False
    trades_filled += 1
    return True


def decide(line):
    """The decision for one candle line. Every line is answered, an unreadable one with hold."""
    global cash, equity, peak_equity, step, last_t, forced_done
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return HOLD
    if not isinstance(c, dict):
        return HOLD
    asset = c.get("asset")
    t = c.get("t")
    open_ = c.get("open")
    high = c.get("high")
    low = c.get("low")
    close = c.get("close")
    if not isinstance(asset, str) or asset not in state:
        return HOLD
    if type(t) is not int:
        return HOLD
    for v in (open_, high, low, close):
        if not (isinstance(v, str) and v.isascii() and v.isdigit() and len(v) <= 20):
            return HOLD
    if (asset, t) in seen_lines:
        return HOLD  # same-step duplicate line: ignore it
    seen_lines.add((asset, t))
    o, h, l, k = int(open_), int(high), int(low), int(close)
    st = state[asset]

    # Step advance: a new t means the previous step completed; refresh the target picks.
    if last_t is None:
        last_t = t
        step = 0
    elif t > last_t:
        step += 1
        last_t = t
        recompute_targets()

    # Fill inference: the pending order (if any) filled at this candle's open.
    apply_fill(asset, t, o)

    # Adapter: normalise this candle into the asset's history (always, whatever we decide).
    st.opens.append(o)
    st.highs.append(h)
    st.lows.append(l)
    st.closes.append(k)
    latest_close[asset] = k

    # Cash/equity: total holdings at latest closes; peak and drawdown for the risk gates.
    equity = total_holdings()
    if equity > peak_equity:
        peak_equity = equity

    # Momentum sample for this step (percentiles below read the history without this sample).
    mom = momentum_ppm(st.closes)
    if mom is not None:
        st.mom_hist.append(mom)

    # No new order while any order is still unconfirmed (its fill is not yet inferred).
    if any(state[a].pending is not None for a in ASSETS):
        return HOLD

    # --- exits for the asset we hold (only ever one) ---
    if st.held:
        if k > st.pos_peak:
            st.pos_peak = k
        if k * 1000000 >= st.cost * (1000000 + TRAIL_ARM_PPM):
            st.armed = True
        exit_now = False
        if step >= TOTAL_STEPS - LAST_CLOSE_STEPS:
            exit_now = True  # last 12 steps: close everything back to BTC
        elif k * 1000000 < st.cost * (1000000 - st.stop_ppm):
            exit_now = True  # stop-loss vs cost
        elif st.armed and k * 1000000 <= st.pos_peak * (1000000 - TRAIL_BACK_PPM):
            exit_now = True  # trailing take-profit: 2% retrace from the peak
        elif not ma_gt(st.closes, FAST_N, SLOW_N) or (mom is not None and mom < 0):
            exit_now = True  # reverse cross or momentum turned negative
        if exit_now:
            st.pending = ("sell", t, 0, 100)
            return {"action": "sell", "pct": 100}
        return HOLD

    # Flat overall? (We hold only one coin at a time; if another asset is held, wait.)
    if any(state[a].held for a in ASSETS):
        return HOLD

    # --- entries (flat, nothing pending) ---
    if step < WARMUP_STEPS:
        return HOLD
    if step >= TOTAL_STEPS - LAST_CLOSE_STEPS:
        return HOLD
    if trades_filled >= MAX_TRADES:
        return HOLD
    if step < cooldown_until:
        return HOLD
    if drawdown_ppm() > DD_STOP_PPM:
        return HOLD  # drawdown > 8%: no new opens

    # Forced entry: still 0 filled trades by step 240 -> one 20% open, tight -2% stop.
    if trades_filled == 0 and step >= FORCE_STEP and not forced_done:
        if asset == forced_target:
            forced_done = True
            st.stop_ppm = FORCED_STOP_PPM
            spend = equity * BUY_PCT // 100
            st.pending = ("buy", t, spend, BUY_PCT)
            return {"action": "buy", "pct": BUY_PCT}
        return HOLD

    # Normal entry: only the strongest-signal asset, and only while its signal still holds.
    if asset != target or not long_signal(asset):
        return HOLD
    pct = BUY_PCT
    if drawdown_ppm() <= DD_TIER_PPM:
        hist = st.mom_hist[:-1]  # prior samples only
        if len(hist) >= STRONG_MIN_SAMPLES and mom is not None:
            srt = sorted(hist)
            p75 = srt[(STRONG_PCTILE * len(srt)) // 100]
            if mom >= p75:
                pct = STRONG_PCT
    if drawdown_ppm() > DD_LIMIT_PPM:
        pct = BUY_PCT  # drawdown > 5%: 20% tier only
    st.stop_ppm = STOP_PPM
    spend = equity * pct // 100
    st.pending = ("buy", t, spend, pct)
    return {"action": "buy", "pct": pct}


def main():
    """Answer every line on stdin (split on "\n" alone; an empty one too, with a hold) with one
    decision line on stdout, flushed at once, until end of input."""
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(decide(line), separators=(",", ":")) + "\n")
        out.flush()


main()
