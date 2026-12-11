# BTC Ledger bot

A trading bot for the make.fun bounty
**[BTC Ledger: Trade 14 Assets, Keep the Most BTC](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)**.

It starts with 1 BTC of paper money and trades ETH, SOL and RAY against BTC on
15-minute candles (288 steps), judged on final BTC × (1 − worst drawdown).
See `STRATEGY.md` for how it decides.

## Run

The grader runs:

```
python3 -P -s main.py
```

`main.py` reads newline-delimited JSON candles on stdin and answers each line with
exactly one JSON decision line on stdout (`{"action":"hold"}` or
`{"action":"buy","pct":N}` / `{"action":"sell","pct":N}`, N a whole number 20–100),
then exits at end of input. Python 3.13, standard library only, no network, fully
deterministic.

## Backtest

`backtest.py` replays the kit's practice candles (Dec 1–4, 288 steps) through the bot
exactly as the house harness would (fill at next open, 0.3% fee, exact integer pBTC
math) and prints final BTC, worst drawdown and score. It also verifies determinism
by running the bot twice and comparing the decision logs.

```
python3 backtest.py            # uses ./main.py and the kit dataset
python3 backtest.py ./main.py  # explicit bot path
```

Practice result (see `backtest.log`): final **1.0189 BTC**, worst drawdown **1.95%**,
score **0.9990 BTC**, 12 filled trades, deterministic. The house momentum baseline
scores 0.6209 on the same window.

## Files

- `main.py` — the bot
- `STRATEGY.md` — how it decides
- `backtest.py` — practice-window simulator + determinism check
- `backtest.log` — latest backtest output
- `baseline.log` — the house momentum baseline on the same window, for reference
- `LICENSE` — MIT
