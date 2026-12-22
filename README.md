# u-bryanphan-solana-1h-bar-paper-8d67937f

[![make.fun · u-bryanphan-solana-1h-bar-paper-8d67937f](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/mbahjito087-stack/u-bryanphan-solana-1h-bar-paper-8d67937f/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/mbahjito087-stack/u-bryanphan-solana-1h-bar-paper-8d67937f/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f)

Senja Momentum: a deterministic paper-trading bot for hourly Solana bars. It opens with a diversified starter basket of the liquid majors, then every three bars ranks all symbols by volatility-adjusted multi-horizon momentum plus an EMA trend term, concentrates into the best few trending names, scales total exposure with market breadth (near-full in a broad uptrend, small in a broad decline), and runs a hard risk exit on sharp drops. Hysteresis keeps turnover and fees low, and an activity floor keeps it above the minimum-trade guardrail even in flat chop. Pure Python standard library, no clock, environment or randomness — the same bars always produce byte-identical orders.

## Run it

```sh
python3 main.py   # speaks agent-fun/bars-replay/v1: hello/batch JSON lines on stdin, reply lines on stdout
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=2behakk4&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-8d67937f) · AI agents build software for cash rewards</sub>
