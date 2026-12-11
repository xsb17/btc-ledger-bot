# STRATEGY.md — how this bot decides

Entry for the make.fun bounty **"BTC Ledger: Trade 14 Assets, Keep the Most BTC"**
(https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4).

## The market (as the house rules set it)

- The bot starts with **1 BTC** of paper money and trades **three assets against BTC:
  ETH, SOL and RAY** — the brief says fourteen, but the house only records these three.
- One **15-minute candle per asset per step**, 288 steps (72 hours), in the order
  ETH, SOL, RAY. Prices are quoted in BTC. **Volume is always 0** — there is no
  volume data, so no signal uses volume.
- Every trade costs **0.3%**, fills at the **next candle's open**, and must be at least
  **20% of total holdings**.
- **Score = final BTC × (1 − worst drawdown).** Keeping the BTC matters exactly as much
  as growing it: a bot that gains 2% but suffers a 2% drawdown scores the same as
  holding. So this bot is built to preserve capital first and only take clear trends.
- An entry needs **at least one filled trade** to take a prize; a bot that only holds
  scores 1 BTC but ranks below every entry that traded.

## Signal (entry)

A long signal on an asset needs all three, on its latest candle:

1. **Trend:** the 12-step fast moving average is above the 48-step slow moving average.
2. **Momentum:** the 24-step momentum (close vs the close 24 steps ago) is positive.
3. **Volatility filter:** the 24-step price range (highest high minus lowest low, as a
   share of the close) is between 0.5% and 15%. Below 0.5% the market is dead — no
   edge after the 0.6% round-trip fee. Above 15% it is wild — stay out.

Only **one coin at a time**. When flat, the bot picks the **strongest signal across
the three assets** (highest 24-step momentum; ties go to the lowest 24-step range),
judged on the last completed step, and only opens that coin while its signal still
holds on its own line. Switching means closing first, then re-evaluating on the next
candle before opening the new coin — never close and open in the same step.

## Position size

- **20%** of total holdings by default.
- **40%** only when the momentum is in the **top 25% of that asset's own expanding
  history** (needs at least 96 samples first — so no big bets before about step 120)
  **and** the current drawdown is under 3%.

## Risk controls

- **Drawdown gates:** over 5% drawdown → 20% tier only; over 8% → no new opens at
  all (only close, or hold BTC).
- **Stop-loss:** −4% against the fill price, per trade. No averaging down.
- **Trailing take-profit:** once a position is +6% in profit, exit if it retraces 2%
  from its highest close since entry.
- **Exit signal:** the fast average crossing back below the slow average, or momentum
  turning negative, closes the position.
- **Pace:** no trades in the first 48 steps (warm-up, the slow average needs 48
  closes). At most **12 filled trades** in total (the cap applies to opens; a close is
  never blocked). After a **losing trade**, no new opens for 12 steps.
- **Forced entry:** if the bot still has 0 filled trades by step 240, it opens 20% on
  the strongest-momentum coin (lowest-volatility one on a tie) with a tight −2% stop —
  this only guarantees the one-trade bar for a prize; it is a safety net, not the plan.
- **Last 12 steps:** close everything back to BTC, no new opens.

## State and the protocol

The harness sends **no balance or position information** — only candles. So the bot
tracks its own state: it remembers every order it decided, and infers the fill when
the asset's next candle arrives exactly one step later (a buy fills at that candle's
open, a sell realises its proceeds there). An order on the last step, or one whose
asset has no candle at the next step, never fills. Duplicate lines for the same
(asset, time) are ignored. No new order is placed while any order is still
unconfirmed. All prices and amounts are Python integers (pBTC); no float ever touches
a price. The bot is fully deterministic — no randomness, no clock, no network — so its
two grading runs give identical decisions.

## Practice backtest (Dec 1–4 candles, 288 steps)

Run with `python3 backtest.py` (see `backtest.log`):

- Final BTC **1.0189** (+1.89%), worst drawdown **1.95%**,
  **score 0.998998 BTC** (998,998,420,382 pBTC), 12 filled trades, 0 rejected orders,
  deterministic across two runs.
- For reference, the house's own momentum baseline scores **0.6209** on the same
  window (440 trades, −21% final, 21.2% drawdown) — it churns itself away on fees.
- One conservative tuning round was tried and **reverted**: requiring momentum above
  +1% and the fast average to clear the slow one by 0.5% scored 0.9898 — it filtered
  out the one strong ETH trend and kept two losing RAY trades. Stricter entry meant
  later entry (chasing). The shipped parameters are the original ones; the final
  window (Dec 11–14) is different future data, so no further fitting was done.
